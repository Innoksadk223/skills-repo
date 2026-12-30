/**
 * Prompt Translator — Pi extension.
 *
 * For an ordinary user prompt, ask the local read-only wiki probe for short
 * term hints and append them to the model request for the current run only.
 *
 * Boundaries:
 * - The user's message is not modified, and no extra message is written to
 *   the session (the hint rides on the `context` hook, which is a per-request
 *   copy; it never reaches the transcript or the TUI).
 * - Probe runs locally via `~/.agents/skills/prompt-translator/scripts/translator_tool.py`
 *   with `probe --format pi`, stdin JSON and no shell. No network, no files
 *   written, no logs.
 * - Empty output, a non-zero exit, a timeout or any error simply injects
 *   nothing.
 */

import { spawn } from "node:child_process";
import { existsSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";

const TOOL_PATH = join(
	homedir(),
	".agents",
	"skills",
	"prompt-translator",
	"scripts",
	"translator_tool.py",
);

// Use the system Python when present (macOS ships /usr/bin/python3; probe needs only the standard library).
const PYTHON = existsSync("/usr/bin/python3") ? "/usr/bin/python3" : "python3";

const HINT_TYPE = "prompt-translator-wiki-hints";
const PROBE_TIMEOUT_MS = 1200;
const MAX_OUTPUT_CHARS = 8192;
const OPEN_TAG = "<wiki_term_hints>";
const CLOSE_TAG = "</wiki_term_hints>";

function isHintBlock(text: string): boolean {
	const trimmed = text.trim();
	return (
		trimmed.startsWith(OPEN_TAG) &&
		trimmed.endsWith(CLOSE_TAG) &&
		trimmed.length <= MAX_OUTPUT_CHARS
	);
}

/**
 * Run the read-only probe for one prompt. Resolves to the hint block, or null
 * whenever there is nothing safe to inject.
 */
function probeHints(prompt: string, signal?: AbortSignal): Promise<string | null> {
	return new Promise((resolve) => {
		let settled = false;
		let child: ReturnType<typeof spawn> | undefined;
		let timer: ReturnType<typeof setTimeout> | undefined;

		const finish = (value: string | null) => {
			if (settled) return;
			settled = true;
			if (timer) clearTimeout(timer);
			if (signal) signal.removeEventListener("abort", onAbort);
			resolve(value);
		};
		const killChild = () => {
			try {
				child?.kill("SIGKILL");
			} catch {
				// ignore
			}
		};
		const onAbort = () => {
			killChild();
			finish(null);
		};

		try {
			// An expanded /skill:... command carries the full skill text; the skill itself
			// decides whether to search, so do not probe that block.
			if (!prompt.trim() || prompt.trimStart().startsWith("<skill ")) return finish(null);
			if (!existsSync(TOOL_PATH)) return finish(null);
			if (signal?.aborted) return finish(null);

			child = spawn(PYTHON, [TOOL_PATH, "probe", "--format", "pi"], {
				stdio: ["pipe", "pipe", "ignore"],
				windowsHide: true,
			});

			let stdout = "";
			let overflow = false;

			timer = setTimeout(() => {
				killChild();
				finish(null);
			}, PROBE_TIMEOUT_MS);
			timer.unref?.();

			if (signal) signal.addEventListener("abort", onAbort, { once: true });

			child.stdout?.setEncoding("utf8");
			child.stdout?.on("data", (chunk: string) => {
				if (overflow) return;
				stdout += chunk;
				if (stdout.length > MAX_OUTPUT_CHARS) {
					overflow = true;
					killChild();
					finish(null);
				}
			});

			child.on("error", () => finish(null));
			child.on("close", (code) => {
				if (code !== 0 || overflow) return finish(null);
				const text = stdout.trim();
				finish(isHintBlock(text) ? text : null);
			});

			child.stdin?.on("error", () => {
				// stdin may close early if the child exits; the close handler decides.
			});
			// Host JSON for probe: source marks a non-Alma host, so probe skips its
			// thread-id check while keeping cron/system and content skip rules.
			child.stdin?.end(JSON.stringify({ source: "pi", input: { content: prompt } }));
		} catch {
			finish(null);
		}
	});
}

export default function promptTranslatorExtension(pi: ExtensionAPI) {
	// Hint block for the current run only; cleared when the run settles.
	let hintBlock: string | null = null;

	pi.on("before_agent_start", async (event, ctx) => {
		hintBlock = null;
		if (event.messageType !== "user") return;
		const prompt = typeof event.prompt === "string" ? event.prompt : "";
		hintBlock = await probeHints(prompt, ctx.signal);
	});

	pi.on("context", (event) => {
		if (!hintBlock) return;
		const already = event.messages.some(
			(message) =>
				typeof message === "object" &&
				message !== null &&
				"customType" in message &&
				(message as { customType?: unknown }).customType === HINT_TYPE,
		);
		if (already) return;
		const hint = {
			role: "custom",
			customType: HINT_TYPE,
			content: hintBlock,
			display: false,
			timestamp: Date.now(),
		};
		return {
			messages: [...event.messages, hint as unknown as (typeof event.messages)[number]],
		};
	});

	pi.on("agent_settled", () => {
		hintBlock = null;
	});
	pi.on("session_shutdown", () => {
		hintBlock = null;
	});
}
