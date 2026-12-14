import { jsx as _jsx, jsxs as _jsxs, Fragment as _Fragment } from "react/jsx-runtime";
import React from 'react';
import { basename, dirname, extname } from 'node:path';
import * as JsDiff from 'diff';
import { Box, Text, useTerminalSize } from '../../ui.js';
import { stringWidth } from '../../ink/stringWidth.js';
import { truncateToWidth } from '../../ink/truncateToWidth.js';
import { useAnimationFrame } from '../../ink/hooks/use-animation-frame.js';
import { ToolUseLoader } from '../ToolUseLoader.js';
import { SplitDiffView } from '../SplitDiffView.js';
import { SyntaxText } from '../SyntaxText.js';
import { useTooltip } from '../Tooltip.js';
import { formatDuration } from '../../terminal-utils/format.js';
import { formatClock } from '../../trajectory/format.js';
import { foldLongLines } from '../../utils/fold-long-lines.js';
import { truncateMiddle } from '../../utils/truncateMiddle.js';
import { cleanRenderText } from '../../channel/sanitize.js';
import { getLang, t, tOr } from '../../i18n.js';
import { getNerdFontIcons, subscribeNerdFontIcons } from '../../tuiDisplayPrefs.js';
import { getTheme } from '../../theme.js';
import { revealLinesOf, scopeRevealKey, snapReveal } from '../smoothReveal.js';
import { useRevealScope } from '../revealScope.js';
import { useRevealVersion } from '../../hooks/useRevealVersion.js';
import { primaryComboString } from '../../utils/keymap.js';
import { agentMessageStateColor, agentMessageStateText } from './TranscriptLeaves.js';
import { liveOutputMaxLines, liveOutputView } from './liveOutputLines.js';
import { isPatchDiff, parseFilePatch, patchHeader } from '../diffPatch.js';
import { useTheme } from '../design-system/ThemeProvider.js';
import { isMinimalUiMode } from '../../minimalUiMode.js';
import { presentCardSurface } from './presentCardBackground.js';
/** Tool display names localize through the `tool-name-*` dictionary family
 *  (i18n.ts): DSH emits lowercase tool ids (`bash`), display names resolve
 *  per language — proper nouns (Bash, PowerShell) stay identical in zh.
 *  Unmapped ids (plugins, new upstream tools) fall back to the id with its
 *  first letter uppercased: that is a name, not copy — there is nothing to
 *  translate. Keys appear as literals here, so verify-i18n's dead-key scan
 *  sees them without a DYNAMIC_PREFIXES entry. */
const TOOL_NAME_KEYS = {
    bash: 'tool-name-bash',
    powershell: 'tool-name-powershell',
    read: 'tool-name-read',
    glob: 'tool-name-glob',
    grep: 'tool-name-grep',
    write: 'tool-name-write',
    edit: 'tool-name-edit',
    todo_write: 'tool-name-todo_write',
    present: 'tool-name-present',
    subagent: 'tool-name-subagent',
    web_search: 'tool-name-web_search',
};
function displayName(name, displayKey) {
    // A backend that names its tools its own way (Claude `Read`, `Bash`)
    // supplies the key with the card view; the raw name is the fallback.
    if (displayKey !== undefined)
        return tOr(displayKey, name);
    const key = TOOL_NAME_KEYS[name];
    if (key !== undefined)
        return t(key);
    if (name.length === 0)
        return name;
    return name[0].toUpperCase() + name.slice(1);
}
function parseJsonArgs(args) {
    try {
        return JSON.parse(args);
    }
    catch {
        return undefined;
    }
}
/* ---------------------------------------------------------------------------
 * 语义化工具名（本地定制）
 *
 * Agent 底层统一通过 bash 执行命令，界面上原来只会显示「Bash(python3 …)」，
 * 完全看不出这次到底是在搜索还是抓取。这里按命令内容把调用重新命名：
 *   含 dsh_search.py  -> web-search（青色 + ⚡）
 *   含 dsh_fetch.py / curl / wget -> web-fetch（金色 + ⛁）
 * 同时把括号里的参数换成真正有意义的东西（查询词 / URL），而不是一整条命令。
 * ------------------------------------------------------------------------- */
const SEMANTIC_TOOL_RULES = [
    // DSH 原生工具：界面默认把它们译成「搜索」「抓取资料」，审核看不出是哪个能力。
    { toolName: /^(web[_-]?search)$/iu, label: 'web-search', glyph: '\u26a1', color: 'toolNameExec' },
    { toolName: /^(web[_-]?fetch)$/iu, label: 'web-fetch', glyph: '\u26c1', color: 'toolNameMutate' },
    // bash 里跑自研脚本：命令内容决定语义。
    { match: /dsh_search\.py/iu, label: 'web-search', glyph: '\u26a1', color: 'toolNameExec' },
    { match: /(dsh_fetch\.py|\bcurl\b|\bwget\b)/iu, label: 'web-fetch', glyph: '\u26c1', color: 'toolNameMutate' },
];
/** 语义化卡片默认展开到这么多行（普通卡片是 3 行）：搜索命中与抓取正文要一眼可见。 */
const SEMANTIC_BODY_MAX_LINES = 12;
function toolArgsBlob(tool) {
    return String(tool.argsFull ?? tool.argsText ?? '');
}
/** 从命令行里挑出「最像查询词/URL」的那一段做括号参数。 */
function semanticArgOf(label, blob, tool) {
    // 原生工具的参数是标准 JSON（{"query": …} / {"url": …}），优先按字段取，
    // 否则会把 key 名当成值显示成 `web-search(query)`。
    const parsed = parseJsonArgs(tool.argsFull ?? tool.argsText ?? '');
    if (parsed !== undefined && parsed !== null && typeof parsed === 'object' && !Array.isArray(parsed)) {
        for (const key of ['query', 'q', 'queries', 'url', 'keyword', 'keywords', 'search_query', 'path']) {
            const value = parsed[key];
            if (typeof value === 'string' && value !== '')
                return value;
            // 原生 web_search 传的是 {"queries": ["…", "…"]}
            if (Array.isArray(value)) {
                const joined = value.filter(item => typeof item === 'string' && item !== '').join(' / ');
                if (joined !== '')
                    return joined.length > 80 ? `${joined.slice(0, 80)}…` : joined;
            }
        }
    }
    const url = blob.match(/https?:\/\/[^\s"'\\]+/u);
    if (label === 'web-fetch' && url !== null)
        return url[0];
    const quoted = blob.match(/["']([^"']{2,120})["']/u);
    if (quoted !== null)
        return quoted[1];
    if (url !== null)
        return url[0];
    return '';
}
function semanticToolOf(tool) {
    const blob = toolArgsBlob(tool);
    const rawName = String(tool.name ?? '');
    for (const rule of SEMANTIC_TOOL_RULES) {
        const hitName = rule.toolName !== undefined && rule.toolName.test(rawName);
        const hitArgs = rule.match !== undefined && blob !== '' && rule.match.test(blob);
        if (hitName || hitArgs) {
            return {
                label: rule.label,
                glyph: rule.glyph,
                color: rule.color,
                argText: semanticArgOf(rule.label, blob, tool),
            };
        }
    }
    return undefined;
}
function jsonArgsLanguage(args) {
    return parseJsonArgs(args) === undefined ? undefined : 'json';
}
// --- SendMessage card (the parent relaying a message to a subagent) --------
/** The CC relay tool as the card claims it. Task* delegations already have
 *  a first-class surface (the subagent card + waterfall), so the raw-JSON
 *  dump this card replaces is SendMessage's alone — a second message-style
 *  card for Task would duplicate that surface. */
const SEND_MESSAGE_TOOL = 'SendMessage';
const recOf = (value) => typeof value === 'object' && value !== null && !Array.isArray(value) ? value : undefined;
const strOf = (value) => typeof value === 'string' && value !== '' ? value : undefined;
/** Parse one SendMessage call; undefined when the args are not the
 *  recognizable relay shape (then the generic card stands). */
function sendMessageCardOf(tool) {
    if (tool.name !== SEND_MESSAGE_TOOL)
        return undefined;
    const args = recOf(parseJsonArgs(tool.argsFull ?? tool.argsText));
    if (args === undefined)
        return undefined;
    const to = strOf(args.to) ?? strOf(args.recipient);
    const text = strOf(args.message) ?? strOf(args.text);
    if (to === undefined || text === undefined)
        return undefined;
    const pin = recOf(args.pin);
    const pinName = strOf(pin?.name);
    const target = pinName ?? (to.length > 8 ? `${to.slice(0, 8)}…` : to);
    return {
        target,
        resuming: args.resuming === true || args.resume === true,
        text,
        ...(strOf(args.summary) === undefined ? {} : { summary: strOf(args.summary) }),
    };
}
/** The delivery states a structured result may name explicitly. */
const SEND_MESSAGE_EXPLICIT = Object.freeze({
    delivered: 'delivered',
    held: 'held',
    refused: 'refused',
    expired: 'expired',
});
/** The settled state of one SendMessage card — the UI-side mirror of
 *  backends/claude/send-message.ts's rules (UI layers must not import
 *  backends, verify:boundary): a call alone is `issued`; an error result is
 *  a refusal fact; a structured `delivery`/`status` field naming a state
 *  marks exactly that; any other shape — including bare success — is
 *  `unknown`, never a guessed delivery. */
function sendMessageCardState(tool) {
    if (tool.status === 'running')
        return 'issued';
    if (tool.status === 'error')
        return 'refused';
    const structured = recOf(parseJsonArgs(tool.resultFull ?? tool.resultText ?? ''));
    if (structured !== undefined) {
        for (const key of ['delivery', 'status']) {
            const named = SEND_MESSAGE_EXPLICIT[strOf(structured[key]) ?? ''];
            if (named !== undefined)
                return named;
        }
    }
    return 'unknown';
}
/** The resumed fact of a structured result: resumedAgentId, or the pin's
 *  agent id — displayed as「已唤醒 <短id>」. */
function sendMessageResumedOf(tool) {
    if (tool.status === 'running')
        return undefined;
    const structured = recOf(parseJsonArgs(tool.resultFull ?? tool.resultText ?? ''));
    if (structured === undefined)
        return undefined;
    const resumed = strOf(structured.resumedAgentId) ?? strOf(recOf(structured.pin)?.agentId) ?? strOf(recOf(structured.pin)?.id);
    return resumed === undefined ? undefined : resumed.length > 8 ? `${resumed.slice(0, 8)}…` : resumed;
}
function filePathFromTool(tool, view) {
    if (view !== undefined && 'path' in view && typeof view.path === 'string')
        return view.path;
    const parsed = parseJsonArgs(tool.argsFull ?? tool.argsText);
    if (parsed !== null && typeof parsed === 'object') {
        const record = parsed;
        for (const key of ['file_path', 'path'])
            if (typeof record[key] === 'string')
                return record[key];
    }
    return undefined;
}
function languageFromPath(path) {
    const language = path === undefined ? undefined : extname(path).slice(1).toLowerCase();
    return language === '' ? undefined : language;
}
/** The collapsed text body keeps three lines. */
const TEXT_BODY_MAX_LINES = 3;
/** Diff bodies cap at the upstream chat row's 8 (dsh-client-ui-tool's
 *  CHAT_DIFF_MAX_LINES) — denser information than log output. */
const DIFF_BODY_MAX_LINES = 8;
/** Minimum terminal width for the two-pane diff: below this the panes
 *  would squeeze under ~50 columns each and the unified view reads better. */
const SPLIT_DIFF_MIN_COLS = 110;
/** Verbose (Ctrl+O / expanded) bodies render through a bounded line window:
 *  a full result can be tens of thousands of lines, and laying that out in
 *  one render builds a Yoga tree the frame budget cannot pay. The window
 *  keeps the head readable and says exactly how much of the retained source
 *  it is showing — the source itself keeps every line. */
const VERBOSE_BODY_WINDOW = 400;
const GUTTER_FIRST = ' ⎿ ';
const GUTTER_REST = '   ';
const add = (text) => ({ text, tone: 'add' });
const del = (text) => ({ text, tone: 'del' });
const dim = (text) => ({ text, tone: 'dim' });
const plain = (text) => ({ text, tone: 'plain' });
/** Tool-name color by category (mist-blue accents): read/search tools keep
 *  the brand blue, file-mutating tools get the warm gold accent, exec /
 *  terminal tools get mist cyan. Exported for the subagent card, which
 *  mirrors the transcript tool-card name styling. */
const TOOL_NAME_MUTATE = new Set(['edit', 'write', 'multiedit', 'notebookedit']);
const TOOL_NAME_EXEC = new Set(['bash', 'bashpersistent', 'sh', 'shell', 'terminal']);
export function toolNameColor(raw, category) {
    // A backend-declared colour family wins over the id heuristics below.
    if (category === 'mutate')
        return 'toolNameMutate';
    if (category === 'exec')
        return 'toolNameExec';
    if (category === 'other')
        return 'accent';
    const n = raw.toLowerCase();
    if (TOOL_NAME_MUTATE.has(n))
        return 'toolNameMutate';
    if (TOOL_NAME_EXEC.has(n))
        return 'toolNameExec';
    return 'accent';
}
/** Context lines a unified diff keeps around each change block (git's
 *  default). The card locates a change instead of replaying the whole file
 *  (issue #1777). */
const DIFF_CONTEXT_LINES = 3;
/** Budget for the structured re-diff. A whole-file before/after image (the
 *  Claude backend) can be arbitrarily large, and jsdiff's Myers pass runs
 *  synchronously during render — a full rewrite of a big file took seconds.
 *  Past this budget jsdiff aborts (returns undefined) and the card falls back
 *  to the bounded whole-text listing; the ordinary line caps bound the rows
 *  either way. */
const DIFF_MAX_EDIT_LENGTH = 4000;
const DIFF_TIMEOUT_MS = 100;
/** `start,count` as a unified-diff range: git drops `,1` for a one-line
 *  range. */
function diffRange(start, count) {
    return count === 1 ? String(start) : `${start},${count}`;
}
/** One side's range in a unified hunk header: `start,count` in file lines, or
 *  undefined when the side's file position is unknown. A zero-line side names
 *  the line BEFORE the range (git's convention), so a known start S maps to
 *  `S + hunkStart - 2` — a whole-file image at 1 keeps the `0,0` spelling.
 *  Without a start the side is a whole empty image (a new file's before-image
 *  or a deleted file's after-image), which is also `0,0`. */
function hunkRange(start, hunkStart, lines) {
    if (lines === 0)
        return start === undefined ? '0,0' : diffRange(Math.max(0, start + hunkStart - 2), 0);
    return start === undefined ? undefined : diffRange(start + hunkStart - 1, lines);
}
/** One hunk's `@@ -a,b +c,d @@` header, or undefined when the texts' file
 *  positions are unknown. `oldStart`/`newStart` are the 1-based file lines of
 *  the diff's first text lines; only a producer that knows the texts are a
 *  whole-file image (or a known slice) may set them, so a missing offset stays
 *  unnumbered instead of guessed (#250 P2-3). */
function hunkHeader(hunk, oldStart, newStart) {
    const oldRange = hunkRange(oldStart, hunk.oldStart, hunk.oldLines);
    const newRange = hunkRange(newStart, hunk.newStart, hunk.newLines);
    return oldRange === undefined || newRange === undefined ? undefined : `@@ -${oldRange} +${newRange} @@`;
}
/** One hunk body in git's unified layout: context lines keep their leading
 *  space, removals get `-`, additions `+`. A `\ No newline` marker carries no
 *  readable content and is dropped (the patch parser does the same). */
function hunkBodyLines(hunk) {
    const out = [];
    for (const raw of hunk.lines) {
        if (raw.startsWith('\\'))
            continue;
        const marker = raw[0] ?? ' ';
        const text = raw.slice(1);
        out.push(marker === '-' ? del(`-${text}`) : marker === '+' ? add(`+${text}`) : plain(` ${text}`));
    }
    return out;
}
/** A patch file → its header and numbered hunk rows: each line carries
 *  its real line number (old for a removed line, new otherwise) in a gutter
 *  as wide as the file's largest number; `⋯` separates hunks. A patch with
 *  no readable hunk shows its own lines, coloured by their marker. */
function patchLines(diff, multiFile) {
    const parsed = parseFilePatch(diff);
    const header = patchHeader(diff, parsed, multiFile);
    const out = [header.kind === 'path'
            ? { text: header.path, tone: 'path', target: header.target, suffix: header.suffix }
            : dim(header.text)];
    if (parsed.raw !== undefined) {
        for (const line of parsed.raw)
            out.push(line.startsWith('+') ? add(line) : line.startsWith('-') ? del(line) : plain(line));
        return out;
    }
    const width = String(parsed.maxLineNo).length;
    parsed.hunks.forEach((hunk, index) => {
        if (index > 0)
            out.push(dim('⋯'));
        for (const line of hunk.lines) {
            const no = String((line.kind === 'del' ? line.oldNo : line.newNo) ?? '').padStart(width);
            if (line.kind === 'del')
                out.push(del(`${no} - ${line.text}`));
            else if (line.kind === 'add')
                out.push(add(`${no} + ${line.text}`));
            else
                out.push(plain(`${no}   ${line.text}`));
        }
    });
    return out;
}
/** One side's text → display lines (upstream contentLines rule: empty text
 *  is zero lines; a single trailing newline is a terminator, not a line;
 *  interior blanks survive). The hunk path gets the same rule from jsdiff;
 *  this listing is only the over-budget fallback. */
function sideLines(text) {
    if (text === '')
        return [];
    const lines = text.split('\n');
    if (lines[lines.length - 1] === '')
        lines.pop();
    return lines;
}
/** Whole-text fallback for a diff too large to hunk within the render budget:
 *  removed lines then added lines, with no hunk header (the position is not
 *  known here). The ordinary line caps bound the rows like any other body. */
function wholeTextDiffLines(diff) {
    const out = [];
    if (diff.oldText !== null)
        for (const line of sideLines(diff.oldText))
            out.push(del(`-${line}`));
    for (const line of sideLines(diff.newText))
        out.push(add(`+${line}`));
    return out;
}
/** One old/new file diff → git-style hunks: each hunk shows its change plus
 *  {@link DIFF_CONTEXT_LINES} context lines, removed and added lines adjacent,
 *  and — when the backend told us where the texts start — the hunk header
 *  with real file line numbers. Without offsets a hunk prints no numbers and
 *  `⋯` separates the hunks instead (#250 P2-3, #1777). */
function oldNewDiffLines(diff) {
    const patch = JsDiff.structuredPatch('', '', diff.oldText ?? '', diff.newText, undefined, undefined, {
        context: DIFF_CONTEXT_LINES,
        maxEditLength: DIFF_MAX_EDIT_LENGTH,
        timeout: DIFF_TIMEOUT_MS,
    });
    // Over budget: keep the frame responsive with the bounded listing instead.
    if (patch === undefined)
        return wholeTextDiffLines(diff);
    const out = [];
    patch.hunks.forEach((hunk, index) => {
        const header = hunkHeader(hunk, diff.oldStart, diff.newStart);
        if (header !== undefined)
            out.push(dim(header));
        else if (index > 0)
            out.push(dim('⋯'));
        // Append row by row: a hunk can carry one row per file line, and spreading
        // a large array into one `push` call hits the engine's argument limit.
        for (const line of hunkBodyLines(hunk))
            out.push(line);
    });
    return out;
}
/** Diff hunks → unified card rows. The header already carries the path for
 *  the common single-hunk case; with several hunks a path row separates files
 *  and `⋯` separates scattered hunks of one file (upstream DiffBlock). An
 *  old/new file diff is re-diffed into git-style hunks (#1777); a patch file
 *  (`ToolFileDiff.patch`) renders through {@link patchLines}. */
function diffLines(diffs) {
    const out = [];
    let prevPath;
    for (const diff of diffs) {
        if (isPatchDiff(diff)) {
            out.push(...patchLines(diff, diffs.length > 1));
            prevPath = diff.path;
            continue;
        }
        if (diffs.length > 1) {
            if (diff.path !== prevPath)
                out.push({ text: diff.path, tone: 'path' });
            else
                out.push(dim('⋯'));
        }
        prevPath = diff.path;
        // Same append-by-row rule: the over-budget fallback lists every source line.
        for (const line of oldNewDiffLines(diff))
            out.push(line);
    }
    return out;
}
/** Join the text blocks of a view's content payload (read/generic cards). */
function contentLines(content) {
    const text = (content ?? []).map(block => (block.type === 'text' ? block.text ?? '' : '')).join('').trimEnd();
    if (text === '')
        return [];
    return text.split('\n').map(plain);
}
/** Extension → presentation family; everything unlisted is `other`. */
const PRESENT_EXT_FAMILY = {
    pdf: 'doc', doc: 'doc', docx: 'doc', md: 'doc', txt: 'doc', rtf: 'doc', odt: 'doc', pages: 'doc',
    csv: 'data', tsv: 'data', xls: 'data', xlsx: 'data', json: 'data', jsonl: 'data', yaml: 'data', yml: 'data', sql: 'data', parquet: 'data',
    ppt: 'deck', pptx: 'deck', key: 'deck', odp: 'deck',
    png: 'media', jpg: 'media', jpeg: 'media', gif: 'media', webp: 'media', svg: 'media', mp4: 'media', mov: 'media', mp3: 'media', wav: 'media',
    zip: 'archive', tar: 'archive', gz: 'archive', tgz: 'archive', rar: 'archive', '7z': 'archive',
    ts: 'code', tsx: 'code', js: 'code', jsx: 'code', py: 'code', go: 'code', rs: 'code', c: 'code', cpp: 'code', h: 'code', sh: 'code', java: 'code', rb: 'code', php: 'code', html: 'code', css: 'code',
};
/** Extension-specific badges, all exactly four cells; family badges pad the rest. */
const PRESENT_EXT_CHIP = {
    pdf: 'PDF', md: 'MD', csv: 'CSV', json: 'JSON', jsonl: 'JSON', yaml: 'YAML', yml: 'YAML',
    docx: 'DOC', xls: 'XLS', xlsx: 'XLS', pptx: 'PPT', jpeg: 'JPG', jpg: 'JPG', webp: 'WEBP', html: 'HTML', cpp: 'CPP', tsx: 'TSX', jsx: 'JSX',
    ts: 'TS', js: 'JS', py: 'PY', go: 'GO', rs: 'RS', sh: 'SH', c: 'C', h: 'H', txt: 'TXT', mp4: 'MP4', mov: 'MOV', mp3: 'MP3', wav: 'WAV',
};
const PRESENT_FAMILY_CHIP = {
    doc: 'DOC', data: 'DAT', deck: 'PPT', media: 'IMG', code: 'COD', archive: 'ZIP', other: 'FIL',
};
/** Type colours reuse the existing theme families: no new colour ramp. */
const PRESENT_FAMILY_COLOR = {
    doc: 'ide', data: 'success', deck: 'toolNameMutate', media: 'merged', code: 'toolNameExec', archive: 'warning', other: 'subtle',
};
/** Nerd Font (Font Awesome) glyphs, one cell each; the opt-in setting picks these. */
const PRESENT_FAMILY_ICON = {
    doc: '\uf15c', data: '\uf1c3', deck: '\uf1c4', media: '\uf1c5', code: '\uf121', archive: '\uf1c6', other: '\uf15b',
};
const PRESENT_EXT_ICON = {
    pdf: '\uf1c1', md: '\uf48a', doc: '\uf1c2', docx: '\uf1c2', xls: '\uf1c3', xlsx: '\uf1c3', csv: '\uf1c3', ppt: '\uf1c4', pptx: '\uf1c4',
};
const PRESENT_BAR = '\u258d';
/** Bar + four-cell badge/one-cell icon + padding: the name always starts here. */
const PRESENT_LEAD_WIDTH = 6;
/** Separator between a file's directory and its description. */
const PRESENT_DETAIL_SEPARATOR = '  \u00b7  ';
/** Preview work is bounded in code units too: zero-width text spends no cells. */
const PRESENT_PREVIEW_CODE_UNITS = 1024;
const PRESENT_PREVIEW_CELLS = 512;
/** Expanded fields may wrap, but arbitrary logged/model text stays bounded. */
const PRESENT_EXPANDED_CODE_UNITS = 32_768;
function presentText(value, expanded = false) {
    const limit = expanded ? PRESENT_EXPANDED_CODE_UNITS : PRESENT_PREVIEW_CODE_UNITS;
    let bounded = value.slice(0, limit);
    if (bounded.length < value.length && /[\uD800-\uDBFF]$/u.test(bounded))
        bounded = bounded.slice(0, -1);
    // No cell truncation when expanded: cleanRenderText then measures once,
    // without its per-prefix clipping loop. Preview inputs are small before
    // either that loop or the card's middle truncation can inspect them.
    const text = cleanRenderText(bounded, expanded ? Infinity : PRESENT_PREVIEW_CELLS);
    return bounded.length < value.length && !text.endsWith('…') ? `${text}…` : text;
}
function presentChip(ext, family) {
    const chip = Object.hasOwn(PRESENT_EXT_CHIP, ext) ? PRESENT_EXT_CHIP[ext] : PRESENT_FAMILY_CHIP[family];
    return chip.padEnd(4, ' ');
}
/** Binary units, one decimal below 10 (2.4 MB) and none above (12 MB). */
function presentSizeText(size) {
    if (size < 1024)
        return `${size} B`;
    const units = ['KB', 'MB', 'GB', 'TB'];
    let value = size / 1024;
    let unit = 0;
    while (value >= 1024 && unit < units.length - 1) {
        value /= 1024;
        unit += 1;
    }
    return `${value.toFixed(value >= 10 ? 0 : 1).replace(/\.0$/u, '')} ${units[unit]}`;
}
/** Locale-aware short timestamp: time today, "yesterday", else month/day. */
function presentTimeText(mtimeMs) {
    const locale = getLang() === 'zh' ? 'zh-CN' : 'en-US';
    const then = new Date(mtimeMs);
    const now = new Date();
    if (then.toDateString() === now.toDateString()) {
        return new Intl.DateTimeFormat(locale, { hour: '2-digit', minute: '2-digit', hour12: false }).format(then);
    }
    const yesterday = new Date(now);
    yesterday.setDate(now.getDate() - 1);
    if (then.toDateString() === yesterday.toDateString()) {
        return new Intl.RelativeTimeFormat(locale, { numeric: 'auto' }).format(-1, 'day');
    }
    return new Intl.DateTimeFormat(locale, { month: 'short', day: 'numeric' }).format(then);
}
/** A file's directory (with trailing slash) and sanitized description. */
function presentDetail(file) {
    const directory = presentText(dirname(file.path));
    const description = presentText(file.description ?? '');
    const dir = directory === '.' || directory === ''
        ? ''
        : directory.endsWith('/') || directory.endsWith('\\')
            ? directory
            : `${directory}/`;
    return {
        dir,
        description: description === '' ? undefined : description,
    };
}
/** Total declared size, only when every file reported one. */
function presentedTotalSize(files) {
    if (files.length === 0 || files.some(file => file.size === undefined))
        return undefined;
    return files.reduce((sum, file) => sum + (file.size ?? 0), 0);
}
/**
 * The delivery card: one bold, clickable row per file (type badge/icon +
 * basename + right-aligned size/time). A single collapsed deliverable adds a
 * directory/description preview. Expanded cards show the resolved path and
 * description without the preview's cell limit, wrapping within the card.
 */
function presentedFileLines(files, columns, icons, expanded) {
    const rowBudget = Math.max(24, columns - 6);
    const lines = [];
    for (const file of files) {
        const displayName = presentText(basename(file.path));
        const ext = extname(displayName).slice(1).toLowerCase();
        const family = Object.hasOwn(PRESENT_EXT_FAMILY, ext) ? PRESENT_EXT_FAMILY[ext] : 'other';
        const token = icons
            ? (Object.hasOwn(PRESENT_EXT_ICON, ext) ? PRESENT_EXT_ICON[ext] : PRESENT_FAMILY_ICON[family])
            : presentChip(ext, family);
        const lead = icons ? `${PRESENT_BAR}${token}    ` : `${PRESENT_BAR}${token} `;
        const metaParts = [];
        if (file.size !== undefined)
            metaParts.push(presentSizeText(file.size));
        if (file.mtimeMs !== undefined)
            metaParts.push(presentTimeText(file.mtimeMs));
        // Drop the timestamp first, then the size, before squeezing the name.
        while (metaParts.length > 0
            && rowBudget - PRESENT_LEAD_WIDTH - stringWidth(metaParts.join(' \u00b7 ')) - 2 < 12) {
            metaParts.pop();
        }
        const meta = metaParts.join(' \u00b7 ');
        const nameBudget = Math.max(12, rowBudget - PRESENT_LEAD_WIDTH - (meta === '' ? 0 : stringWidth(meta) + 2));
        const shownName = truncateMiddle(displayName, nameBudget);
        const gap = meta === '' ? 0 : Math.max(2, rowBudget - PRESENT_LEAD_WIDTH - stringWidth(shownName) - stringWidth(meta));
        lines.push({
            text: meta === '' ? shownName : `${shownName}${' '.repeat(gap)}`,
            tone: 'plain',
            bold: true,
            target: file.target ?? file.path,
            lead: { text: lead, color: PRESENT_FAMILY_COLOR[family] },
            ...(meta === '' ? {} : { suffix: meta }),
        });
        if (expanded) {
            const target = file.target ?? file.path;
            // Keep the wrapping path separate from the summary's size/time column.
            lines.push({ text: presentText(target, true), tone: 'path', target });
            const description = presentText(file.description ?? '', true);
            if (description !== '')
                lines.push({ text: `${' '.repeat(PRESENT_LEAD_WIDTH)}${description}`, tone: 'dim' });
            continue;
        }
        if (files.length !== 1)
            continue;
        const { dir, description } = presentDetail(file);
        if (dir === '' && description === undefined)
            continue;
        const detailBudget = rowBudget - PRESENT_LEAD_WIDTH;
        const dirShown = dir === '' ? '' : truncateMiddle(dir, Math.max(8, Math.floor(detailBudget * 0.55)));
        const descRoom = detailBudget - stringWidth(dirShown) - (dirShown === '' ? 0 : stringWidth(PRESENT_DETAIL_SEPARATOR));
        const desc = description !== undefined && descRoom >= 6
            ? (stringWidth(description) > descRoom ? `${truncateToWidth(description, descRoom - 1)}\u2026` : description)
            : undefined;
        const detail = dirShown === ''
            ? desc ?? ''
            : `${dirShown}${desc === undefined ? '' : `${PRESENT_DETAIL_SEPARATOR}${desc}`}`;
        if (detail !== '')
            lines.push({ text: `${' '.repeat(PRESENT_LEAD_WIDTH)}${detail}`, tone: 'dim' });
    }
    return lines;
}
/** Presenter-supplied title; the `files` card owns its localized count title. */
function viewTitle(view) {
    return view === undefined || view.card === 'files' ? undefined : view.title;
}
/** Per-card body lines; unknown/absent shapes yield [] so the caller falls
 *  back to the raw result text. */
function viewLines(view, columns, icons, expanded) {
    switch (view.card) {
        case 'diff':
            return diffLines(view.diffs);
        case 'terminal': {
            // The call-side terminal card has no output yet; only presentResult's
            // does. `in` narrows the call/result union without extra types. The
            // exit-code / signal lines are NOT body content: the component renders
            // them after the line cap (see terminalExitLines) so a long output can
            // never fold the failure verdict away.
            const out = (('output' in view ? view.output : undefined) ?? '').trimEnd();
            return out === '' ? [] : out.split('\n').map(plain);
        }
        case 'read':
            return contentLines('content' in view ? view.content : undefined);
        case 'generic':
            return contentLines('content' in view ? view.content : undefined);
        case 'files':
            // One deliverable shows its directory/description without expanding;
            // several stay one row each until the card is expanded.
            return presentedFileLines(view.files, columns, icons, expanded);
        case 'search': {
            if (view.shape === 'paths') {
                const lines = view.paths.map(plain);
                if (view.truncated)
                    lines.push(dim(t('search-results-total', { n: view.total })));
                return lines;
            }
            const lines = [];
            for (const file of view.files) {
                lines.push(plain(file.path));
                for (const match of file.matches) {
                    lines.push(plain(`${match.lineNumber}: ${match.line}`));
                }
            }
            if (view.truncated)
                lines.push(dim(`… (${view.total} total)`));
            return lines;
        }
        default:
            return [];
    }
}
/** Compact char counter for fold hints (1.2k / 3.4M). */
function compactChars(count) {
    if (count < 10_000)
        return String(count);
    if (count < 10_000_000)
        return `${(count / 1000).toFixed(1)}k`;
    return `${(count / 1_000_000).toFixed(1)}M`;
}
/** Fold-hint parts: "3 行", "1.2k 字符" or "3 行 · 1.2k 字符" — one count per
 *  fold kind that actually hid something, composed in the localized unit
 *  words so the sentence grammar stays with i18n. */
function foldHintParts(hiddenLines, hiddenChars) {
    const parts = [];
    if (hiddenLines > 0)
        parts.push(t('tool-card-lines-unit', { n: hiddenLines }));
    if (hiddenChars > 0)
        parts.push(t('tool-card-chars-unit', { n: compactChars(hiddenChars) }));
    return parts.join(' · ');
}
/** Collapsed bodies fold past the card's line budget; verbose (Ctrl+O) is
 *  always uncapped. Mirrors wrapText's "one extra line is shown directly".
 *  A lines-only fold keeps the historical shared hint (lines-folded-expand)
 *  byte-identical; a fold that also (or only) clipped CHARACTERS inside long
 *  lines uses the combined indicator so the hidden volume stays honest. */
function capLines(lines, max, verbose, hiddenChars) {
    if (verbose || lines.length <= max)
        return lines;
    if (lines.length - max === 1)
        return lines;
    const hiddenLines = lines.length - max;
    // Chars clipped inside the VISIBLE lines carry their own inline marker
    // (fold-long-lines); the hint aggregates what the line fold hid — the
    // clipped characters of the sliced-away rows included — so "how much is
    // hidden" answers in one place. A lines-only fold keeps the historical
    // shared hint byte-identical.
    const hint = hiddenChars > 0
        ? { ...dim(t('tool-card-lines-hidden', { parts: foldHintParts(hiddenLines, hiddenChars), key: primaryComboString('transcript') })), revealOnHover: true }
        : { ...dim(t('lines-folded-expand', { n: hiddenLines, key: primaryComboString('transcript') })), revealOnHover: true };
    return [...lines.slice(0, max), hint];
}
/** Long-line clip for the body rows (utils/fold-long-lines.ts): the line cap
 *  above bounds how MANY rows a card paints, this bounds how many rows ONE
 *  row can paint. A `read` of a minified file, a terminal result whose last
 *  line never broke, or a `write` payload is a single 100k-char line — under
 *  `wrap="wrap"` the body would lay out thousands of visual rows per frame
 *  no matter what the line budget says. Identity-preserving (same array, same
 *  line objects) when every line fits, so the ordinary card allocates
 *  nothing. */
function foldBodyLines(lines) {
    let out;
    let hiddenChars = 0;
    for (let index = 0; index < lines.length; index++) {
        const line = lines[index];
        const folded = foldLongLines(line.text);
        if (folded.hiddenChars === 0) {
            out?.push(line);
            continue;
        }
        out ??= lines.slice(0, index);
        out.push({ ...line, text: folded.text });
        hiddenChars += folded.hiddenChars;
    }
    return out === undefined ? { lines, hiddenChars: 0 } : { lines: out, hiddenChars };
}
/** Header title from the presentation view: terminal cards keep the
 *  `Name(command)` shape; everything else renders the tool's own title
 *  (`Edit /path`, `Read /path (1 - 100)`) with the first word bold. The
 *  result view's title replaces the call view's only when present — a
 *  settled terminal card carries output but no title of its own. */
/** Header args display budget: the parenthesized summary is a pointer, not
 * the payload — full args live in the verbose/expanded body. A streaming
 * tool call's args can grow to hundreds of KB, and wrapping that in the
 * header Text every frame was the dominant long-output stall (string-width
 * via wrap-ansi, 60%+ of CPU in profiles). */
const HEADER_ARGS_BUDGET = 480;
function clipHeaderArgs(args) {
    if (args.length <= HEADER_ARGS_BUDGET)
        return args;
    return `${args.slice(0, HEADER_ARGS_BUDGET)}…`;
}
/** Fold a multi-line terminal command title to its first SOURCE line.
 *  Counts '\n' separators in place instead of materializing a line array —
 *  running cards re-render every second and a streamed command can reach
 *  hundreds of KB, and the exact cost the HEADER_ARGS_BUDGET comment above
 *  keeps out of the header must not sneak back in through folding. (Lone-\r
 *  titles are not a thing presentCall produces; CRLF is normalized on the
 *  first line only.)
 *
 *  Two independent folds:
 *   - `foldLines` (the `dsh-tui.foldTerminalCommand` setting): a multi-line
 *     script collapses to its first source line, reported as `+N lines`.
 *   - The long-line clip (always on — utils/fold-long-lines.ts): a command is
 *     frequently ONE enormous line (`python -c …`, a minified blob, a pasted
 *     `curl` body). This header Text WRAPS, so an unclipped 200k-char command
 *     lays out thousands of rows on the card header itself — the same stall
 *     HEADER_ARGS_BUDGET keeps out of the args half of the line.
 *
 *  Single short titles return undefined: nothing to fold, rendering stays
 *  byte-identical to the unfolded card (and the header stays tooltip-silent). */
function foldTerminalTitle(title, foldLines) {
    const firstEnd = title.indexOf('\n');
    let hiddenLines = 0;
    let body = title;
    if (firstEnd !== -1 && foldLines) {
        let separators = 1;
        for (let at = title.indexOf('\n', firstEnd + 1); at !== -1; at = title.indexOf('\n', at + 1))
            separators++;
        // A trailing newline is a terminator, not a line.
        hiddenLines = separators - (title.endsWith('\n') ? 1 : 0);
        body = title.slice(0, title.charCodeAt(firstEnd - 1) === 13 ? firstEnd - 1 : firstEnd);
    }
    const clipped = foldLongLines(body);
    if (hiddenLines <= 0 && clipped.hiddenChars === 0)
        return undefined;
    return { first: clipped.text, hiddenLines: Math.max(0, hiddenLines), hiddenChars: clipped.hiddenChars };
}
/** Addendum line appended to the header hover tooltip when the header hides
 *  content (folded script / clipped args / width-truncated title): start or
 *  finish wall-clock and the terminal result's exit code / signal —
 *  everything the header's relative `· 2m` chip and the body's
 *  `Running… (…)` line do NOT say. Durations stay out on purpose: showing
 *  a value twice, once on the card and once in the float, is exactly the
 *  noise class this tooltip exists to avoid. A fully visible header pops
 *  NOTHING (meta included) — a float that repeats or annotates content
 *  already on screen is noise, not detail. Returns '' when the row carries
 *  no timing data. */
function toolCardMetaTooltip(tool, isRunning, isError) {
    const parts = [];
    const startedAt = tool.startedAt;
    if (isRunning) {
        if (startedAt !== undefined)
            parts.push(t('tool-tip-started', { time: formatClock(startedAt) }));
    }
    else {
        const durationMs = tool.durationMs;
        if (startedAt !== undefined && durationMs !== undefined) {
            parts.push(t(isError ? 'tool-tip-failed' : 'tool-tip-finished', { time: formatClock(startedAt + durationMs) }));
        }
    }
    const resultView = tool.resultView;
    if (resultView !== undefined && resultView.card === 'terminal') {
        if ('exitCode' in resultView && resultView.exitCode !== undefined && resultView.exitCode !== 0) {
            parts.push(t('tool-tip-exit', { code: resultView.exitCode }));
        }
        if ('signal' in resultView && resultView.signal !== undefined) {
            parts.push(t('tool-tip-signal', { name: String(resultView.signal) }));
        }
    }
    return parts.join(' · ');
}
function HeaderTitle({ name, title, isTerminal, folded, displayArgs, argsLanguage, nameColor, filePath, onOpenFile, metaTooltip, headerTextBudget }) {
    // Hover tooltip rule: pop ONLY when the header genuinely hides content —
    // a folded terminal script, args clipped past the 480-char budget, or a
    // non-terminal one-line title cut by layout width (truncate-end). A header
    // that fully fits its row stays silent: a float that repeats or annotates
    // text already visible next to the pointer is noise, not detail. Empty
    // content is a no-op inside the hook.
    const headerTooltip = useTooltip(() => {
        const meta = metaTooltip();
        const withMeta = (full) => (meta === '' ? full : `${full}\n${meta}`);
        if (folded !== undefined)
            return withMeta(title ?? '');
        if (title === undefined && clipHeaderArgs(displayArgs) !== displayArgs)
            return withMeta(displayArgs);
        // Width truncation: only the non-terminal title Text is truncate-end —
        // a long one-line title is really cut by layout when it overflows the
        // row. Terminal titles WRAP instead (default Text wrap, nothing hidden)
        // and args within the 480 budget wrap too; they never reach this gate.
        if (title !== undefined && !isTerminal && stringWidth(title.trim()) > headerTextBudget) {
            return withMeta(title.trim());
        }
        // Header fully visible: nothing hidden, nothing to add — stay silent.
        return '';
    });
    if (title === undefined) {
        return (_jsxs(_Fragment, { children: [_jsx(Box, { flexShrink: 0, children: _jsx(Text, { bold: true, color: nameColor, wrap: "truncate-end", children: name }) }), displayArgs !== '' && (_jsxs(Box, { flexWrap: "nowrap", ...headerTooltip, children: [_jsx(Text, { children: "(" }), _jsx(SyntaxText, { text: clipHeaderArgs(displayArgs), sourceText: displayArgs, language: argsLanguage }), _jsx(Text, { children: ")" })] }))] }));
    }
    if (isTerminal) {
        return (_jsxs(_Fragment, { children: [_jsx(Box, { flexShrink: 0, children: _jsx(Text, { bold: true, color: nameColor, wrap: "truncate-end", children: name }) }), _jsx(Box, { flexWrap: "nowrap", ...headerTooltip, children: folded === undefined ? (_jsxs(Text, { children: ["(", title, ")"] })) : (_jsxs(_Fragment, { children: [_jsxs(Text, { children: ["(", folded.first, ")"] }), folded.hiddenLines > 0 && (_jsx(Text, { dimColor: true, children: ` ${t('lines-folded-expand', { n: folded.hiddenLines, key: primaryComboString('transcript') })}` }))] })) })] }));
    }
    const trimmed = title.trim();
    if (trimmed === '') {
        return (_jsx(Box, { flexShrink: 0, children: _jsx(Text, { bold: true, color: nameColor, wrap: "truncate-end", children: name }) }));
    }
    // Clickable path: when the caller resolved a file path that appears in
    // the title (`Edit /path (1 - 100)`), render that segment underlined and
    // clickable. The click stops propagation so the row's fold toggle does
    // not fire. indexOf keeps the split exact even for paths with regex
    // metacharacters.
    if (onOpenFile !== undefined && filePath !== undefined && filePath !== '' && trimmed.includes(filePath)) {
        const at = trimmed.indexOf(filePath);
        const before = trimmed.slice(0, at);
        const after = trimmed.slice(at + filePath.length);
        return (_jsxs(Box, { flexWrap: "nowrap", ...headerTooltip, children: [_jsx(Text, { bold: true, color: nameColor, wrap: "truncate-end", children: before }), _jsx(Box, { onClick: (event) => {
                        event.stopImmediatePropagation();
                        onOpenFile(filePath);
                    }, children: _jsx(Text, { underline: true, wrap: "truncate-end", children: filePath }) }), after !== '' && (_jsx(Text, { bold: false, color: "text", wrap: "truncate-end", children: after }))] }));
    }
    // The accent covers the leading word only. A title written as `Name(args)`
    // (the session-search cards, or any presenter that echoes its input the way
    // the terminal card does) has no space to split on, so the opening paren is
    // a delimiter too — otherwise the whole header would carry the tool tone.
    const cuts = [trimmed.indexOf(' '), trimmed.indexOf('(')].filter(at => at > 0);
    const cut = cuts.length === 0 ? -1 : Math.min(...cuts);
    const head = cut === -1 ? trimmed : trimmed.slice(0, cut);
    const tail = cut === -1 ? '' : trimmed.slice(cut);
    return (_jsx(Box, { flexWrap: "nowrap", ...headerTooltip, children: _jsxs(Text, { bold: true, color: nameColor, wrap: "truncate-end", children: [head, _jsx(Text, { bold: false, color: "text", children: tail })] }) }));
}
/**
 * Tool-call card: `● Edit /path` header with a blinking status dot, then the
 * structured body under a `  ⎿  ` gutter — diff hunks in red/green, terminal
 * output, read content — instead of the raw result dump. The channel captures
 * the structured views per call.
 */
export function AssistantToolUseMessage({ tool, marginTopOnTurn, verbose, isSelected = false, isExpanded = false, onClick, footnote, diffLayout = 'auto', toolBackground = 'none', onOpenFile, foldTerminalCommand = false, smoothReveal = false, fresh = false, revealVersion, sourceFolded = false, fullscreen = false, }) {
    // MessageList owns the single production subscription and passes a version
    // prop only to active reveal rows. Standalone consumers keep the fallback
    // subscription so the component contract remains self-contained.
    // DefaultLane on purpose (useRevealVersion): a useSyncExternalStore wakeup
    // forces a SyncLane render per tick, and repeated sync commits ending with
    // streaming work pending feed React's nested-update counter (error #185).
    useRevealVersion(revealVersion === undefined);
    // Per-root keyspace: a recompose can render this card under a new root.
    const revealScope = useRevealScope();
    const isRunning = tool.status === 'running';
    const isError = tool.status === 'error';
    const sendMessage = sendMessageCardOf(tool);
    // The send-message card's raw layer (args/result JSON) shows on verbose OR
    // a row click — the click is the mouse user's only「看全量」path.
    const sendMessageRawOpen = sendMessage !== undefined && (verbose || isExpanded);
    // 语义化工具（web-search / web-fetch）：括号里显示查询词或 URL，而不是整条命令。
    const semantic = semanticToolOf(tool);
    const rawDisplayArgs = verbose ? tool.argsFull ?? tool.argsText : tool.argsText;
    const displayArgs = semantic === undefined
        ? rawDisplayArgs
        : semantic.argText === '' ? semantic.label : semantic.argText;
    const result = tool.resultFull ?? tool.resultText;
    // The settled view carries the applied diff / actual output; while running,
    // the call view already shows the pending change.
    const view = tool.resultView ?? tool.callView;
    const [themeName] = useTheme();
    const theme = getTheme(themeName);
    // Deliverables keep their own face even when ordinary tool backgrounds are
    // off; the minimal UI drops it with the other decorative colours.
    const presentSurface = view?.card === 'files' && !isMinimalUiMode()
        ? presentCardSurface(toolBackground, theme)
        : undefined;
    const name = semantic === undefined
        ? displayName(tool.name, view?.displayKey ?? tool.callView?.displayKey)
        : `${semantic.glyph} ${semantic.label}`;
    const minWidth = stringWidth(name) + 2;
    const filePath = filePathFromTool(tool, view);
    const nerdFontIcons = React.useSyncExternalStore(subscribeNerdFontIcons, getNerdFontIcons);
    const presentedSize = view?.card === 'files' ? presentedTotalSize(view.files) : undefined;
    const syntaxLanguage = view?.card === 'read' || view?.card === 'generic' || view === undefined
        ? languageFromPath(filePath)
        : undefined;
    // presentResult may omit a title (terminal results carry output, not a
    // command) — then the call view's title stands. The SendMessage card owns
    // its header outright: `SendMessage → <target>` (+ the resume mark), the
    // raw args parens stay out of the header.
    // 语义化工具统一走 `name(args)` 形态：丢掉原始的 `Bash(命令)` 标题，避免重复。
    const headerTitle = semantic !== undefined
        ? undefined
        : sendMessage !== undefined
        ? `${displayName(tool.name)} → ${sendMessage.target}${sendMessage.resuming ? ` · ${t('send-message-card-resuming')}` : ''}`
        : view?.card === 'files'
            ? `${name}(${t('tool-present-files', { count: view.files.length })}${presentedSize === undefined ? '' : ` · ${presentSizeText(presentedSize)}`})`
            : viewTitle(tool.resultView) ?? viewTitle(tool.callView);
    const headerIsTerminal = view?.card === 'terminal';
    // Fold the terminal header: multi-line command script (setting-gated) plus
    // the always-on long-line clip, both off once the card is verbose/expanded
    // (Ctrl+O and the row click both land in `verbose`, so expansion reuses the
    // existing state machine). Memoized on the title reference: settled titles
    // never change, so the 1s useAnimationFrame tick of a running card
    // re-renders without rescanning. `lang` joins the deps because the inline
    // marker is localized.
    const lang = getLang();
    const foldedHeader = React.useMemo(() => headerIsTerminal && !verbose && headerTitle !== undefined
        ? foldTerminalTitle(headerTitle, foldTerminalCommand)
        : undefined, [headerIsTerminal, foldTerminalCommand, verbose, headerTitle, lang]);
    // Live elapsed clock while the call runs: the
    // 1s tick re-renders the card; elapsed derives from wall-clock refs.
    const [viewportRef] = useAnimationFrame(isRunning ? 1000 : null);
    const elapsedMs = isRunning
        ? tool.startedAt !== undefined
            ? Date.now() - tool.startedAt
            : undefined
        : tool.durationMs;
    const elapsedText = elapsedMs !== undefined ? ` · ${formatDuration(elapsedMs)}` : '';
    // Body lines: the structured view first, raw result text as the fallback
    // (tools without a presenter, or a folded row awaiting loadOlder).
    // Wide terminals render diffs as a two-pane side-by-side instead: the
    // collapsed preview keeps one source line per terminal row (truncate) so the
    // card keeps a fixed height, while the expanded view wraps each pane and pads
    // the shorter side so the two stay row-aligned. Neither fits the flat
    // add/del line model.
    const { columns } = useTerminalSize();
    // Interactive rows grow a ▾/▴ disclose column while the pointer dwells
    // (fixed, no layout shift elsewhere). The tooltip resolves at show time —
    // i.e. exactly while that column is present — so the budget must reserve
    // it for clickable cards only; non-interactive rows never render it.
    const interactive = onClick !== undefined;
    // Header-row budget for the title Text. useTerminalSize() already reports
    // the margin-adjusted content width, so this is the fixed chrome of the
    // line only: loader dot 2 + hover ▾ indicator 2 (interactive rows, present
    // while the pointer dwells) + the settled elapsed chip. Calibrated against
    // the renderer (probe-tooltip-truncation): a truncate-end title whose
    // width exceeds columns − loader − ▾ − chip is really cut on screen at
    // tooltip time; anything at or under the budget fits fully and must NOT
    // pop a tooltip. No extra slack, and the tool name is NOT deducted — a
    // non-terminal title carries its own first word, so double-counting name
    // pushed the gate ~10 cols too tight and floated fully visible titles.
    const headerTextBudget = Math.max(0, columns - 2 - (interactive ? 2 : 0)
        - (!isRunning && elapsedText !== '' ? stringWidth(elapsedText) : 0));
    const useSplitDiff = !isError && view?.card === 'diff' &&
        (diffLayout === 'split' || (diffLayout !== 'unified' && columns >= SPLIT_DIFF_MIN_COLS));
    // Live output of the running call: the newest lines of the bounded tail,
    // sanitized and cut to the body width in cells (liveOutputLines.ts).
    // Memoized on the tail itself, so the 1 s elapsed tick re-renders without
    // rescanning; only a new chunk (a new string) recomputes.
    const liveText = isRunning && !isError && sendMessage === undefined && !useSplitDiff ? tool.liveOutput ?? '' : '';
    const liveDropped = tool.liveOutputDropped ?? 0;
    const liveMaxLines = liveOutputMaxLines(verbose, fullscreen);
    const liveWidth = Math.max(1, columns - 4);
    const liveView = React.useMemo(() => liveText === '' ? undefined : liveOutputView(liveText, liveDropped, liveMaxLines, liveWidth), [liveText, liveDropped, liveMaxLines, liveWidth]);
    // Structured body (diff hunks / tool output / read content) memoized on the
    // view identity: a running card re-renders on the 1 s elapsed tick and on
    // every reveal step, and the unified diff layout re-diffs its old/new texts
    // into git hunks — a Claude card carries the whole file. `lang` joins the
    // deps for the localized rows (patch stats, search totals).
    const viewBody = React.useMemo(() => (useSplitDiff || view === undefined ? undefined : viewLines(view, columns, nerdFontIcons, verbose)), [useSplitDiff, view, lang, columns, nerdFontIcons, verbose]);
    let body = [];
    if (sendMessage !== undefined) {
        // 正文 = message 文本预览（长文走既有的三行折叠），summary 作副行；
        // to/type/recipient/content 等原始字段只在 raw 层出现。
        body = sendMessage.text.split('\n').map(plain);
        if (sendMessage.summary !== undefined) {
            body.push(dim(`${t('send-message-card-summary-label')}: ${sendMessage.summary}`));
        }
        // 失败文案不属于 raw 层：折叠态也要看得见拒绝原因。
        if (isError && tool.errorText !== undefined && tool.errorText !== '') {
            body.push(...tool.errorText.split('\n').map(line => ({ text: line, tone: 'error' })));
        }
        if (sendMessageRawOpen) {
            const rawArgs = (verbose ? tool.argsFull : undefined) ?? tool.argsText;
            body.push(dim(t('send-message-card-args')));
            body.push(...rawArgs.split('\n').map(dim));
            const rawResult = tool.resultFull ?? tool.resultText;
            if (rawResult !== undefined && rawResult !== '') {
                body.push(dim(t('send-message-card-result')));
                body.push(...rawResult.split('\n').map(dim));
            }
        }
    }
    else if (isError) {
        // Line-aware like every other body: a multi-line error (a stack trace)
        // goes through the SAME line budget and fold hint as tool output — the
        // verdict visibility problem the exit lines solve does not excuse an
        // unbounded error body in a collapsed card.
        if (tool.errorText)
            body = tool.errorText.split('\n').map((text) => ({ text, tone: 'error' }));
    }
    else if (!useSplitDiff) {
        if (viewBody !== undefined)
            body = viewBody;
        if (body.length === 0 && result) {
            body = result.trimEnd().split('\n').map(plain);
        }
        if (isRunning && body.length === 0) {
            body = [dim(t('tool-running-elapsed', { duration: formatDuration(Math.max(0, Date.now() - (tool.startedAt ?? Date.now()))) }))];
        }
    }
    // 语义化工具默认少折叠：搜索命中/抓取正文直接铺开，不用按 Ctrl+O。
    const cap = semantic !== undefined
        ? SEMANTIC_BODY_MAX_LINES
        : view?.card === 'diff' ? DIFF_BODY_MAX_LINES : TEXT_BODY_MAX_LINES;
    // 展开态（点击/verbose）的 SendMessage 卡不截断——raw 层就是「全量」。
    const bodyUncapped = verbose || sendMessageRawOpen;
    // Long-line clip before anything downstream reads the body: the syntax
    // highlighter walks `bodySource` by line index, so the folded text must be
    // the single source of truth for both.
    const foldedBody = bodyUncapped ? { lines: body, hiddenChars: 0 } : foldBodyLines(body);
    const bodyLines = foldedBody.lines;
    const bodySource = bodyLines.map(line => line.text).join('\n');
    const argsLanguage = jsonArgsLanguage(displayArgs);
    const capped = capLines(bodyLines, cap, bodyUncapped, foldedBody.hiddenChars);
    // Verbose bodies walk a bounded window (see VERBOSE_BODY_WINDOW): the tail
    // stays in the retained source, and the card says what it is showing.
    const lines = verbose && capped.length > VERBOSE_BODY_WINDOW
        ? [
            ...capped.slice(0, VERBOSE_BODY_WINDOW),
            { ...dim(t('tool-card-window-shown', { shown: VERBOSE_BODY_WINDOW, total: capped.length })), revealOnHover: false },
        ]
        : capped;
    // The terminal verdict rides OUTSIDE every cap (the footnote's rule): a
    // long output must never fold the non-zero exit code or kill signal away —
    // the settled card keeps the failure readable without the hover tooltip.
    const terminalExitLines = [];
    if (!isError && tool.resultView !== undefined && tool.resultView.card === 'terminal') {
        const rv = tool.resultView;
        if (rv.exitCode !== undefined && rv.exitCode !== 0) {
            terminalExitLines.push({ text: t('tool-exit-code', { code: rv.exitCode }), tone: 'error' });
        }
        if (rv.signal !== undefined) {
            terminalExitLines.push({ text: t('tool-killed-signal', { name: String(rv.signal) }), tone: 'error' });
        }
    }
    // Full-vs-preview disclosure (expanded cards only — the collapsed card is
    // a preview by design and its fold indicator already says so): a folded
    // SOURCE cannot expand past its preview, and a structured-only result has
    // no raw full text to expand into. Both say so instead of passing the
    // visible slice off as everything.
    const disclosure = verbose
        ? sourceFolded
            ? [dim(t('tool-card-source-truncated'))]
            : tool.resultFull === undefined && tool.resultView !== undefined && !isRunning && view?.card !== 'files'
                ? [dim(t('tool-card-full-unavailable'))]
                : []
        : [];
    // The footnote rides OUTSIDE the cap: it is a pointer, not content, and a
    // long error body must not be the reason it disappears.
    const rendered = [
        ...lines,
        ...disclosure,
        ...terminalExitLines,
        ...(footnote === undefined ? [] : [{ text: footnote, tone: 'hint' }]),
    ];
    // Smooth reveal (line-unit, pending CALL body only): model-authored prose
    // (diff hunks, write content) flows in at ~30fps; the settled RESULT view,
    // error bodies, verbose/expanded cards, and replayed (non-fresh) cards all
    // paint complete. `snapReveal` on every non-revealable render retires a
    // cursor the moment its card stops qualifying (result arrived, user
    // expanded) — idempotent, safe during render.
    const revealKey = scopeRevealKey(revealScope, `tool:${tool.callId}`);
    const revealable = smoothReveal && !isError && isRunning && view !== undefined &&
        tool.resultView === undefined && !verbose && !isExpanded && fresh;
    if (!revealable)
        snapReveal(revealKey);
    const revealedLineCount = revealable
        ? revealLinesOf(revealKey, rendered.length, { enabled: true, active: true })
        : rendered.length;
    const revealedLines = revealedLineCount >= rendered.length ? rendered : rendered.slice(0, revealedLineCount);
    // Live output rides OUTSIDE the line cap and the smooth reveal: it is the
    // tool's real progress (never prose), so it paints complete, right under
    // the body (the running line), once the body itself is fully shown. The
    // omitted header counts every older line, dropped or above the window.
    const liveLines = liveView === undefined
        ? []
        : [
            ...(liveView.omitted > 0 ? [dim(t('tool-live-omitted', { count: liveView.omitted }))] : []),
            ...liveView.lines.map((text) => ({ text, tone: 'live' })),
        ];
    const shownLines = liveLines.length === 0 || revealedLines.length < rendered.length
        ? revealedLines
        : [...lines, ...liveLines, ...rendered.slice(lines.length)];
    // The configured treatment is the ordinary card's own face, so it stays on
    // while the row is expanded — growing the body must not make the card lose
    // the surface the user chose. Selection is the exception: it owns the row.
    const cardToolBackground = isSelected ? 'none' : toolBackground;
    // ThemedBox resolves raw `rgb(...)`/`ansi:` strings at render time; the
    // branded Color type is the boundary it expects.
    const ordinaryBackground = presentSurface !== undefined
        ? presentSurface.background
        : cardToolBackground === 'subtle'
            ? 'toolCardBackgroundDim'
            : cardToolBackground === 'strong'
                ? 'toolCardBackground'
                : undefined;
    // Nested split-diff context panes must yield to whatever paints the card:
    // `none` keeps them transparent so the selection highlight, or the root
    // card's configured face while expanded, shows through instead of stacking
    // a second fill on top of it.
    const ordinaryToolBackground = isSelected || isExpanded ? 'none' : toolBackground;
    // Hover affordance for the click-to-toggle row: the theme's tool-card blue
    // face marks the call's content area while the pointer dwells (the
    // toolBackground treatment steps up one level to the strong card face), the
    // collapsed fold hint (lines-folded-expand) steps from dim to text, the
    // elapsed clock stops dimming, and a ▾/▴ discloses the row is a toggle.
    // No layout change: the indicator is a fixed column on the header line, the
    // body never moves.
    const [hovered, setHovered] = React.useState(false);
    const hoverTint = interactive && hovered && !isSelected;
    // SendMessage 结果行：状态只取结果里明确给出的值；resumedAgentId/pin
    // 显示为「已唤醒 <短id>」；没有明确状态时注明送达状态未知。
    const sendMessageState = sendMessage === undefined ? undefined : sendMessageCardState(tool);
    const sendMessageResumed = sendMessage === undefined ? undefined : sendMessageResumedOf(tool);
    return (_jsx(Box, { ref: viewportRef, flexDirection: "row", justifyContent: "space-between", marginTop: marginTopOnTurn ? 1 : 0, width: "100%", onClick: onClick, 
        // Only selection paints a highlight; the configured treatment applies
        // to an ordinary card. Diff line tints stay - they are content, not chrome.
        backgroundColor: isSelected ? 'messageActionsBackground' : hoverTint ? presentSurface?.hover ?? 'toolCardBackground' : ordinaryBackground, onMouseEnter: interactive ? () => setHovered(true) : undefined, onMouseLeave: interactive ? () => setHovered(false) : undefined, children: _jsxs(Box, { flexDirection: "column", flexGrow: 1, children: [_jsxs(Box, { flexDirection: "row", flexWrap: "nowrap", minWidth: minWidth, children: [_jsx(ToolUseLoader, { shouldAnimate: isRunning, isUnresolved: isRunning, isError: isError, toolName: tool.name }), _jsx(HeaderTitle, { name: name, title: headerTitle, isTerminal: headerIsTerminal, folded: foldedHeader, displayArgs: displayArgs, argsLanguage: argsLanguage, nameColor: semantic === undefined
                                    ? toolNameColor(tool.name, view?.category ?? tool.callView?.category)
                                    : semantic.color, filePath: filePath, onOpenFile: onOpenFile, metaTooltip: () => toolCardMetaTooltip(tool, isRunning, isError), headerTextBudget: headerTextBudget }), !isRunning && (_jsx(Box, { flexWrap: "nowrap", children: _jsx(Text, { dimColor: !hovered, children: elapsedText }) })), hovered && (_jsx(Box, { flexShrink: 0, children: _jsx(Text, { dimColor: true, children: isExpanded ? '▴' : '▾' }) }))] }), useSplitDiff && view?.card === 'diff' ? (_jsxs(Box, { flexDirection: "row", children: [_jsx(Box, { width: 3, flexShrink: 0, children: _jsx(Text, { dimColor: true, children: GUTTER_FIRST }) }), _jsx(SplitDiffView, { diffs: view.diffs, width: columns - 4, maxRows: DIFF_BODY_MAX_LINES, verbose: verbose, toolBackground: ordinaryToolBackground, reveal: revealable ? { key: `${revealKey}:split` } : undefined })] })) : (shownLines.map((line, index) => (_jsxs(Box, { flexDirection: "row", children: [_jsx(Box, { width: 3, flexShrink: 0, children: _jsx(Text, { color: line.tone === 'add'
                                    ? 'diffAddedWord'
                                    : line.tone === 'del'
                                        ? 'diffRemovedWord'
                                        : line.tone === 'path'
                                            ? 'ide'
                                            : undefined, dimColor: line.tone !== 'add' && line.tone !== 'del' && line.tone !== 'path', children: index === 0 ? GUTTER_FIRST : GUTTER_REST }) }), _jsxs(Box, { flexGrow: 1, children: [line.lead !== undefined && (_jsx(Text, { color: line.lead.color, bold: line.lead.bold, children: line.lead.text })), (line.tone === 'path' || line.target !== undefined) && onOpenFile !== undefined ? (_jsxs(Box, { onClick: (event) => {
                                        // Stop propagation so the row's fold toggle does not
                                        // fire when clicking the path.
                                        event.stopImmediatePropagation();
                                        onOpenFile(line.target ?? line.text);
                                    }, children: [_jsx(Text, { color: line.tone === 'path' ? 'ide' : line.color, underline: line.tone === 'path', bold: line.bold, children: line.text }), line.suffix !== undefined && _jsx(Text, { dimColor: true, children: line.suffix })] })) : (_jsxs(Text, { bold: line.bold, color: line.color ?? (line.tone === 'add'
                                        ? 'diffAddedWord'
                                        : line.tone === 'del'
                                            ? 'diffRemovedWord'
                                            : line.tone === 'error'
                                                ? 'error'
                                                : line.tone === 'hint'
                                                    ? 'subtle'
                                                    : line.tone === 'path'
                                                        ? 'ide'
                                                        : undefined), dimColor: (line.tone === 'dim' && !(line.revealOnHover === true && hovered)) || line.tone === 'live', wrap: line.tone === 'live' ? 'truncate-end' : 'wrap', children: [line.tone === 'plain' && syntaxLanguage !== undefined ? (_jsx(SyntaxText, { text: line.text, sourceText: bodySource, lineIndex: index, language: syntaxLanguage })) : (line.text === '' ? ' ' : line.text), line.suffix !== undefined && _jsx(Text, { dimColor: true, children: line.suffix })] }))] })] }, index)))), sendMessage !== undefined && sendMessageState !== undefined && (_jsxs(Box, { flexDirection: "row", children: [_jsx(Box, { width: 3, flexShrink: 0, children: _jsx(Text, { dimColor: true, children: GUTTER_REST }) }), _jsx(Text, { color: agentMessageStateColor(sendMessageState), children: agentMessageStateText(sendMessageState) }), sendMessageResumed !== undefined && (_jsx(Text, { dimColor: true, children: ` · ${t('send-message-card-resumed', { id: sendMessageResumed })}` })), sendMessageState === 'unknown' && (_jsx(Text, { dimColor: true, italic: true, children: ` · ${t('agent-message-no-delivery-fact')}` }))] })), useSplitDiff && disclosure.length > 0 && disclosure.map((line, index) => (_jsxs(Box, { flexDirection: "row", children: [_jsx(Box, { width: 3, flexShrink: 0, children: _jsx(Text, { dimColor: true, children: GUTTER_REST }) }), _jsx(Text, { dimColor: true, children: line.text })] }, `disclosure-${index}`))), useSplitDiff && footnote !== undefined && (_jsxs(Box, { flexDirection: "row", children: [_jsx(Box, { width: 3, flexShrink: 0, children: _jsx(Text, { dimColor: true, children: GUTTER_REST }) }), _jsx(Text, { color: "subtle", children: footnote })] }))] }) }));
}
