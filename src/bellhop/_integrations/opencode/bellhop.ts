import * as fs from "node:fs";
import * as net from "node:net";
import * as os from "node:os";
import * as path from "node:path";

const MAX_BYTES = 64 * 1024;
const SOCKET_PATH_LIMIT = 104;
const IDLE_MS = 5000;
const WIRE = 2;
const TRIPLE_QUOTES = /"""|'''/g;
const SESSION_ID_RE = /^ses[A-Za-z0-9_-]+$/;
const STATE_KEY = Symbol.for("bellhop.opencode.v1");

export type DeliveryMode = "queue" | "steer";
export type Request = { header: string; body: string; bodyBytes: number };

export interface OpenCodeSessionRecord {
	id: string;
	parentID?: string | null;
	location?: { directory?: string | null } | null;
	time?: { archived?: number | null; busy?: number | null; idle?: number | null } | null;
}

export interface OpenCodeContextMessage {
	id?: string;
	type?: string;
	text?: string;
}

export interface OpenCodePromptResult {
	id?: string;
	sessionID?: string;
	delivery?: string;
}

export interface OpenCodePluginContext {
	location?: { directory?: string | null } | null;
	session: {
		get(input: { sessionID: string }): Promise<OpenCodeSessionRecord>;
		prompt(input: {
			sessionID: string;
			text: string;
			delivery: DeliveryMode;
		}): Promise<OpenCodePromptResult>;
		context(input: { sessionID: string }): Promise<OpenCodeContextMessage[]>;
	};
}

export type ResolvedRoot =
	| { ok: true; ctx: OpenCodePluginContext; info: OpenCodeSessionRecord; directory: string }
	| { ok: false; code: string; detail: string };

interface HostState {
	locations: Map<string, OpenCodePluginContext>;
	server: net.Server | undefined;
	tempPath: string | undefined;
	socketPath: string | undefined;
	inode: number | undefined;
	exitHooked: boolean;
}

export function configuredRuntimeDir(text: string): string | null | undefined {
	let multiline = false;
	for (const line of text.split("\n")) {
		if ((line.match(TRIPLE_QUOTES) ?? []).length % 2 === 1) {
			multiline = !multiline;
			continue;
		}
		if (multiline) continue;
		if (/^\s*\[/.test(line)) return undefined;
		if (!/^\s*["']?runtime_dir["']?\s*=/.test(line)) continue;
		const found = /^\s*runtime_dir\s*=\s*(?:"([^"\\]*)"|'([^']*)')\s*(?:#.*)?$/.exec(line);
		return found ? (found[1] ?? found[2]) : null;
	}
	return undefined;
}

function fromConfig(env: NodeJS.ProcessEnv): string | null | undefined {
	const home = env.HOME || os.homedir();
	const configHome = env.XDG_CONFIG_HOME || path.join(home, ".config");
	if (!path.isAbsolute(configHome)) return undefined;
	try {
		return configuredRuntimeDir(
			fs.readFileSync(path.join(configHome, "bellhop", "config.toml"), "utf8"),
		);
	} catch {
		return undefined;
	}
}

export function runtimeDir(env: NodeJS.ProcessEnv, uid: number): string | undefined {
	const configured = env.BELLHOP_RUNTIME_DIR ? env.BELLHOP_RUNTIME_DIR : fromConfig(env);
	if (configured === null) return undefined;
	const chosen = configured ?? `/tmp/bellhop-${uid}`;
	return path.isAbsolute(chosen) ? chosen : undefined;
}

export function ensurePrivateDir(dir: string, uid: number): boolean {
	try {
		fs.mkdirSync(dir, { mode: 0o700 });
	} catch {}
	try {
		const info = fs.lstatSync(dir);
		return info.isDirectory() && info.uid === uid && (info.mode & 0o777) === 0o700;
	} catch {
		return false;
	}
}

export function normalizeDir(directory: string): string {
	const resolved = path.resolve(directory);
	try {
		return fs.realpathSync(resolved);
	} catch {
		return resolved;
	}
}

export function parseRequest(raw: Buffer): Request {
	const cut = raw.indexOf(0x0a);
	if (cut < 0) return { header: raw.toString("utf8").trim(), body: "", bodyBytes: 0 };
	const body = raw.subarray(cut + 1);
	return {
		header: raw.subarray(0, cut).toString("utf8").trim(),
		body: body.toString("utf8"),
		bodyBytes: body.length,
	};
}

function firstLine(error: unknown): string {
	const text = error instanceof Error ? error.message : String(error);
	return text.split("\n")[0]?.trim() || "error";
}

function isNotFound(error: unknown): boolean {
	const text = error instanceof Error ? `${error.name} ${error.message}` : String(error);
	return /NotFound|not found/i.test(text);
}

export async function resolveRoot(
	locations: Map<string, OpenCodePluginContext>,
	sessionID: string,
): Promise<ResolvedRoot> {
	if (!SESSION_ID_RE.test(sessionID)) {
		return { ok: false, code: "invalid_session", detail: sessionID || "empty" };
	}
	const contexts = [...locations.values()];
	if (contexts.length === 0) {
		return { ok: false, code: "inactive_location", detail: "no active locations" };
	}
	let info: OpenCodeSessionRecord | undefined;
	let fallbackCtx: OpenCodePluginContext | undefined;
	let lastError: unknown;
	for (const ctx of contexts) {
		try {
			info = await ctx.session.get({ sessionID });
			fallbackCtx = ctx;
			break;
		} catch (error) {
			if (!isNotFound(error)) lastError = error;
		}
	}
	if (!info || !fallbackCtx) {
		if (lastError !== undefined) {
			return { ok: false, code: "lookup_failed", detail: firstLine(lastError) };
		}
		return { ok: false, code: "session_not_found", detail: sessionID };
	}
	if (info.id !== sessionID) {
		return { ok: false, code: "session_mismatch", detail: info.id || "unknown" };
	}
	if (info.parentID) {
		return { ok: false, code: "child_session", detail: info.parentID };
	}
	if (info.time?.archived != null) {
		return { ok: false, code: "archived_session", detail: sessionID };
	}
	const rawDir = info.location?.directory;
	if (typeof rawDir !== "string" || !rawDir) {
		return { ok: false, code: "inactive_location", detail: "session has no directory" };
	}
	const normalized = normalizeDir(rawDir);
	const owner = locations.get(normalized);
	if (!owner) {
		return { ok: false, code: "inactive_location", detail: normalized };
	}
	return { ok: true, ctx: owner, info, directory: normalized };
}

function committedUsers(entries: OpenCodeContextMessage[]): Array<{ id: string; text: string }> {
	const result: Array<{ id: string; text: string }> = [];
	for (const entry of entries) {
		if (
			entry &&
			entry.type === "user" &&
			typeof entry.id === "string" &&
			entry.id.length > 0 &&
			typeof entry.text === "string"
		) {
			result.push({ id: entry.id, text: entry.text });
		}
	}
	return result;
}

export function matchCommitted(
	entries: OpenCodeContextMessage[],
	afterID: string | null,
	nativeID: string | null,
	envelope: string,
): { confirmed: boolean; id?: string } {
	const users = committedUsers(entries);
	let candidates = users;
	if (afterID !== null) {
		const idx = users.findIndex((entry) => entry.id === afterID);
		if (idx >= 0) {
			candidates = users.slice(idx + 1);
		} else if (nativeID !== null) {
			candidates = users.filter((entry) => entry.id === nativeID);
		} else {
			return { confirmed: false };
		}
	}
	const found = candidates.find(
		(entry) => entry.text === envelope && (nativeID === null || entry.id === nativeID),
	);
	return found ? { confirmed: true, id: found.id } : { confirmed: false };
}

export async function handleRequest(
	request: Request,
	locations: Map<string, OpenCodePluginContext>,
	pid: number = process.pid,
): Promise<string> {
	const { header, body, bodyBytes } = request;
	if (header === "ping") {
		const pong = { wire: WIRE, harness: "opencode", pid, locations: locations.size };
		return `ok pong ${JSON.stringify(pong)}\n`;
	}
	const parts = header.split(/\s+/);
	const verb = parts[0];

	if (verb === "probe" && parts.length === 2) {
		const sessionID = parts[1];
		const root = await resolveRoot(locations, sessionID);
		if (!root.ok) return `error ${root.code} ${root.detail}\n`;
		const payload = { wire: WIRE, pid, session: root.info.id, directory: root.directory };
		return `ok root ${JSON.stringify(payload)}\n`;
	}

	if (verb === "checkpoint" && parts.length === 2) {
		const sessionID = parts[1];
		const root = await resolveRoot(locations, sessionID);
		if (!root.ok) return `error ${root.code} ${root.detail}\n`;
		try {
			const users = committedUsers(await root.ctx.session.context({ sessionID }));
			const last = users.length > 0 ? users[users.length - 1].id : null;
			return `ok checkpoint ${JSON.stringify({ count: users.length, last_id: last })}\n`;
		} catch (error) {
			return `error ${firstLine(error)}\n`;
		}
	}

	if (verb === "deliver") {
		const [, when, sessionID, count, ...rest] = parts;
		if ((when !== "boundary" && when !== "interrupt") || rest.length > 0) {
			return `error unknown header ${header}\n`;
		}
		if (!sessionID || !count || !/^\d+$/.test(count)) return "error wire_version\n";
		if (Number(count) !== bodyBytes) return "error truncated\n";
		if (!body) return "error empty message\n";
		const root = await resolveRoot(locations, sessionID);
		if (!root.ok) return `error ${root.code} ${root.detail}\n`;
		const delivery: DeliveryMode = when === "interrupt" ? "steer" : "queue";
		try {
			const sent = await root.ctx.session.prompt({ sessionID, text: body, delivery });
			const sentId = typeof sent?.id === "string" && sent.id ? sent.id : null;
			const sentSession =
				typeof sent?.sessionID === "string" && sent.sessionID ? sent.sessionID : null;
			const reply = { delivery, id: sentId, session: sentSession };
			return `ok ${JSON.stringify(reply)}\n`;
		} catch (error) {
			if (isNotFound(error)) return `error session_not_found ${sessionID}\n`;
			return `error ${firstLine(error)}\n`;
		}
	}

	if (verb === "confirm") {
		const [, sessionID, count, ...rest] = parts;
		if (rest.length > 0) return `error unknown header ${header}\n`;
		if (!sessionID || !count || !/^\d+$/.test(count)) return "error wire_version\n";
		if (Number(count) !== bodyBytes) return "error truncated\n";
		let parsed: unknown;
		try {
			parsed = JSON.parse(body);
		} catch {
			return "error invalid_json\n";
		}
		if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
			return "error invalid_json\n";
		}
		const record = parsed as Record<string, unknown>;
		const afterID = typeof record.after_id === "string" ? record.after_id : null;
		const nativeID = typeof record.native_id === "string" ? record.native_id : null;
		const envelope = record.envelope;
		if (
			(record.after_id !== undefined && record.after_id !== null && afterID === null) ||
			(record.native_id !== undefined && record.native_id !== null && nativeID === null) ||
			typeof envelope !== "string" ||
			!envelope
		) {
			return "error invalid_confirm_payload\n";
		}
		const root = await resolveRoot(locations, sessionID);
		if (!root.ok) return `error ${root.code} ${root.detail}\n`;
		try {
			const entries = await root.ctx.session.context({ sessionID });
			const matched = matchCommitted(entries, afterID, nativeID, envelope);
			return `ok ${JSON.stringify(matched)}\n`;
		} catch (error) {
			return `error ${firstLine(error)}\n`;
		}
	}

	return `error unknown header ${header}\n`;
}

function hostState(): HostState {
	const store = globalThis as Record<PropertyKey, unknown>;
	let state = store[STATE_KEY] as HostState | undefined;
	if (!state) {
		state = {
			locations: new Map(),
			server: undefined,
			tempPath: undefined,
			socketPath: undefined,
			inode: undefined,
			exitHooked: false,
		};
		store[STATE_KEY] = state;
	}
	return state;
}

function unlinkOwnSocket(state: HostState): void {
	try {
		if (state.socketPath && state.inode !== undefined) {
			if (fs.lstatSync(state.socketPath).ino === state.inode) {
				fs.rmSync(state.socketPath);
			}
		}
	} catch {}
	state.socketPath = undefined;
	state.inode = undefined;
}

function stopServer(state: HostState): void {
	state.server?.close();
	state.server = undefined;
	if (state.tempPath) {
		try {
			fs.rmSync(state.tempPath, { force: true });
		} catch {}
		state.tempPath = undefined;
	}
	unlinkOwnSocket(state);
}

function ensureServer(state: HostState, uid: number): void {
	if (state.server) return;
	const dir = runtimeDir(process.env, uid);
	if (!dir) return;
	const target = path.join(dir, `opencode-${process.pid}.sock`);
	if (Buffer.byteLength(target) >= SOCKET_PATH_LIMIT || !ensurePrivateDir(dir, uid)) return;
	const temp = path.join(dir, `.opencode-${process.pid}.tmp`);
	try {
		fs.rmSync(temp, { force: true });
	} catch {
		return;
	}
	const handle = (conn: net.Socket) => {
		const chunks: Buffer[] = [];
		let size = 0;
		let aborted = false;
		conn.setTimeout(IDLE_MS, () => {
			aborted = true;
			conn.destroy();
		});
		conn.on("data", (chunk: Buffer) => {
			if (aborted) return;
			size += chunk.length;
			if (size > MAX_BYTES) {
				aborted = true;
				conn.destroy();
			} else {
				chunks.push(chunk);
			}
		});
		conn.on("end", () => {
			if (aborted || conn.destroyed) return;
			void handleRequest(parseRequest(Buffer.concat(chunks)), state.locations)
				.then((text) => {
					if (!conn.destroyed) conn.end(text);
				})
				.catch((error) => {
					if (!conn.destroyed) conn.end(`error ${firstLine(error)}\n`);
				});
		});
		conn.on("error", () => undefined);
	};
	const listening = net.createServer({ allowHalfOpen: true }, handle);
	const abandon = () => {
		listening.close();
		if (state.server === listening) {
			state.server = undefined;
			state.tempPath = undefined;
			try {
				fs.rmSync(temp, { force: true });
			} catch {}
		}
	};
	listening.on("error", abandon);
	listening.listen(temp, () => {
		if (state.server !== listening) {
			abandon();
			return;
		}
		try {
			fs.chmodSync(temp, 0o600);
			fs.renameSync(temp, target);
			state.tempPath = undefined;
			state.inode = fs.lstatSync(target).ino;
			state.socketPath = target;
		} catch {
			abandon();
		}
	});
	// Never keep the OpenCode server alive or alter host signal handling.
	listening.unref();
	state.server = listening;
	state.tempPath = temp;
	if (!state.exitHooked) {
		state.exitHooked = true;
		process.once("exit", () => unlinkOwnSocket(state));
	}
}

export default {
	id: "bellhop",
	async setup(ctx: OpenCodePluginContext) {
		const uid = process.getuid?.() ?? -1;
		const state = hostState();
		const rawDir = ctx.location?.directory;
		const key = typeof rawDir === "string" && rawDir ? normalizeDir(rawDir) : undefined;
		if (key) state.locations.set(key, ctx);
		ensureServer(state, uid);
		return {
			dispose: () => {
				if (key && state.locations.get(key) === ctx) {
					state.locations.delete(key);
				}
				if (state.locations.size === 0) {
					stopServer(state);
				}
			},
		};
	},
};
