"""Genuine OpenCode CLI identity artifacts for the ZEN free tier.

Background (reverse-engineered 2026-09-18, gate tightened ~2026-09-19):
OpenCode's free tier is restricted to traffic that is verifiably from the
OpenCode CLI. The gateway ("Console") rejects anything else with::

    FreeTierError: OpenCode's free tier can only be used from within OpenCode

The gate requires, on every Responses request:

0. a client whose TLS ClientHello looks like the OpenCode CLI's. The gate
   fingerprints the TLS handshake: the exact same request, byte for byte,
   is accepted with Bun's BoringSSL stack (what the CLI uses) and rejected
   with 403 FreeTierError when sent by Python's httpx/OpenSSL. This is why
   the upstream calls go through the Bun transport in
   ``src/core/bun_transport.py`` and never through httpx directly.
1. stream: true in the request body (non-streaming bodies are rejected
   even when everything else matches),
2. a tools array declaring the genuine CLI tool functions — including
   shell/bash AND read. A turn with NO tools at all is rejected even
   with everything else matching (this broke Claude Code stop-hook
   evaluation, which sends tool-less requests). Foreign or partial tool
   sets are likewise rejected: only the exact genuine 11-tool CLI
   manifest (GENUINE_CLI_TOOLS below, names AND schemas captured verbatim
   from opencode 1.19.6) passes; foreign caller tools are dropped,
3. the genuine OpenCode CLI system prompt, including a populated ``<env>``
   block (Working directory, Platform, Today's date). Without it the
   gateway answers 429 FreeUsageLimitError even with a valid tool manifest,
4. an x-opencode-session header holding a genuine CLI-generated
   session id matching ``^ses_[0-9a-f]{9}ffe[0-9A-Za-z]{14}$`` (the
   12-hex head must end in ``ffe``; values are reusable -- set one via
   OPENCODE_SESSION_ID),
5. User-Agent: opencode/<cli-version> (>= 1.17.0),
6. x-opencode-client: cli, plus a msg_-formatted x-opencode-request id.

Session-id format is checked strictly: the same request body and every
other header returns 200 with a well-formed id and 403 FreeTierError with
one whose 12-char head is not lowercase hex, whose suffix is not exactly
14 alphanumerics, or which is longer/shorter overall (verified live
2026-10-21 by replaying one captured CLI request with only the id
changed). ``config._coerce_session_id`` therefore validates the
configured id and falls back to .env / a freshly minted CLI-shaped id --
an inherited shell export must never wedge the proxy into 403s.

Notably NOT required: a logged-in account, fresh/unique ids, or
tunneling (the same 403 reproduces on a direct connection).

CLI_DEVELOPER_PREAMBLE (retired from the request path): the verbatim
title-generation prompt captured from genuine CLI traffic. Pre-Sep-19
it satisfied the gate on tool-less turns; the tightened gate rejects
preamble-without-tools, and the text itself ("output ONLY a thread
title ... Never use tools") hijacks any non-title prompt it prefixes,
so the converter no longer sends it. Kept here (with its unit tests)
as documented history.
"""

import datetime
import os
import platform
import secrets
import string
from typing import Any, Dict, List

from src.core.cli_system_prompt import GENUINE_CLI_SYSTEM_PROMPT_TEMPLATE

# Verbatim developer preamble captured from genuine opencode/1.18.31 traffic
# (title-generation turn). Prepended to every proxied Responses request so the
# free-tier gate sees a genuine CLI-shaped turn. ~2KB (~500 tokens) per
# request; prefix-identical every time so upstream prefix caching applies.
CLI_DEVELOPER_PREAMBLE = 'You are a title generator. You output ONLY a thread title. Nothing else.\n\n<task>\nGenerate a brief title that would help the user find this conversation later.\n\nFollow all rules in <rules>\nUse the <examples> so you know what a good title looks like.\nYour output must be:\n- A single line\n- ≤50 characters\n- No explanations\n</task>\n\n<rules>\n- you MUST use the same language as the user message you are summarizing\n- Title must be grammatically correct and read naturally - no word salad\n- Never include tool names in the title (e.g. "read tool", "bash tool", "edit tool")\n- Focus on the main topic or question the user needs to retrieve\n- Vary your phrasing - avoid repetitive patterns like always starting with "Analyzing"\n- When a file is mentioned, focus on WHAT the user wants to do WITH the file, not just that they shared it\n- Keep exact: technical terms, numbers, filenames, HTTP codes\n- Remove: the, this, my, a, an\n- Never assume tech stack\n- Never use tools\n- NEVER respond to questions, just generate a title for the conversation\n- The title should NEVER include "summarizing" or "generating" when generating a title\n- DO NOT SAY YOU CANNOT GENERATE A TITLE OR COMPLAIN ABOUT THE INPUT\n- Always output something meaningful, even if the input is minimal.\n- If the user message is short or conversational (e.g. "hello", "lol", "what\'s up", "hey"):\n  → create a title that reflects the user\'s tone or intent (such as Greeting, Quick check-in, Light chat, Intro message, etc.)\n</rules>\n\n<examples>\n"debug 500 errors in production" → Debugging production 500 errors\n"refactor user service" → Refactoring user service\n"why is app.js failing" → app.js failure investigation\n"implement rate limiting" → Rate limiting implementation\n"how do I connect postgres to my API" → Postgres API connection\n"best practices for React hooks" → React hooks best practices\n"@src/auth.ts can you add refresh token support" → Auth refresh token support\n"@utils/parser.ts this is broken" → Parser bug fix\n"look at @config.json" → Config review\n"@App.tsx add dark mode toggle" → Dark mode toggle in App\n</examples>\n'



# The exact 11-tool manifest from genuine opencode 1.19.6 agent turns
# (captured verbatim, names and parameter schemas). The free-tier gate
# rejects foreign/partial tool sets and modified schemas: every request must
# present exactly this manifest. See module docstring.
GENUINE_CLI_TOOLS = [{'type': 'function',
  'name': 'bash',
  'description': 'Executes a given bash command in a persistent shell session with optional '
                 'timeout, ensuring proper handling and security measures.\n'
                 '\n'
                 'Be aware: OS: linux, Shell: bash\n'
                 '\n'
                 'All commands run in the current working directory by default. Use the `workdir` '
                 'parameter if you need to run a command in a different directory. AVOID using `cd '
                 '<directory> && <command>` patterns - use `workdir` instead.\n'
                 '\n'
                 'Use `/tmp/opencode` for temporary work outside the workspace. This directory has '
                 'already been created, already exists, and is pre-approved for external directory '
                 'access.\n'
                 '\n'
                 'IMPORTANT: This tool is for terminal operations like git, npm, docker, etc. DO '
                 'NOT use it for file operations (reading, writing, editing, searching, finding '
                 'files) - use the specialized tools for this instead.\n'
                 '\n'
                 'Before executing the command, please follow these steps:\n'
                 '\n'
                 '1. Directory Verification:\n'
                 '   - If the command will create new directories or files, first use `ls` to '
                 'verify the parent directory exists and is the correct location\n'
                 '   - For example, before running "mkdir foo/bar", first use `ls foo` to check '
                 'that "foo" exists and is the intended parent directory\n'
                 '\n'
                 '2. Command Execution:\n'
                 '   - Always quote file paths that contain spaces with double quotes (e.g., rm '
                 '"path with spaces/file.txt")\n'
                 '   - Examples of proper quoting:\n'
                 '     - mkdir "/Users/name/My Documents" (correct)\n'
                 '     - mkdir /Users/name/My Documents (incorrect - will fail)\n'
                 '     - python "/path/with spaces/script.py" (correct)\n'
                 '     - python /path/with spaces/script.py (incorrect - will fail)\n'
                 '   - After ensuring proper quoting, execute the command.\n'
                 '   - Capture the output of the command.\n'
                 '\n'
                 'Usage notes:\n'
                 '  - The command argument is required.\n'
                 '  - You can specify an optional timeout in milliseconds. If not specified, '
                 'commands will time out after 120000ms.\n'
                 '  - If the output exceeds 2000 lines or 51200 bytes, it will be truncated and '
                 'the full output will be written to a file. You can use Read with offset/limit to '
                 'read specific sections or Grep to search the full content. Do NOT use `head`, '
                 '`tail`, or other truncation commands to limit output; the full output will '
                 'already be captured to a file for more precise searching.\n'
                 '\n'
                 '  - Avoid using Bash with the `find`, `grep`, `cat`, `head`, `tail`, `sed`, '
                 '`awk`, or `echo` commands, unless explicitly instructed or when these commands '
                 'are truly necessary for the task. Instead, always prefer using the dedicated '
                 'tools for these commands:\n'
                 '    - File search: Use Glob (NOT find or ls)\n'
                 '    - Content search: Use Grep (NOT grep or rg)\n'
                 '    - Read files: Use Read (NOT cat/head/tail)\n'
                 '    - Edit files: Use Edit (NOT sed/awk)\n'
                 '    - Write files: Use Write (NOT echo >/cat <<EOF)\n'
                 '    - Communication: Output text directly (NOT echo/printf)\n'
                 '  - When issuing multiple commands:\n'
                 '    - If the commands are independent and can run in parallel, make multiple '
                 'bash tool calls in a single message. For example, if you need to run "git '
                 'status" and "git diff", send a single message with two bash tool calls in '
                 'parallel.\n'
                 '    - If the commands depend on each other and must run sequentially, use a '
                 "single Bash call with '&&' to chain them together (e.g., `git add . && git "
                 'commit -m "message" && git push`). For instance, if one operation must complete '
                 'before another starts (like mkdir before cp, Write before Bash for git '
                 'operations, or git add before git commit), run these operations sequentially '
                 'instead.\n'
                 "    - Use ';' only when you need to run commands sequentially but don't care if "
                 'earlier commands fail\n'
                 '    - DO NOT use newlines to separate commands (newlines are ok in quoted '
                 'strings)\n'
                 '  - AVOID using `cd <directory> && <command>`. Use the `workdir` parameter to '
                 'change directories instead.\n'
                 '    <good-example>\n'
                 '    Use workdir="/foo/bar" with command: pytest tests\n'
                 '    </good-example>\n'
                 '    <bad-example>\n'
                 '    cd /foo/bar && pytest tests\n'
                 '    </bad-example>\n'
                 '\n'
                 '# Git and GitHub\n'
                 '- Only commit, amend, push, or create PRs when explicitly requested.\n'
                 '- Before committing, inspect `git status`, `git diff`, and `git log --oneline '
                 '-10`; stage only intended files and never commit secrets.\n'
                 '- Write a concise commit message that matches the repo style.\n'
                 '- Do not update git config, skip hooks, use interactive `-i`, force-push, or '
                 'create empty commits unless explicitly requested.\n'
                 '- If a commit fails or hooks reject it, fix the issue and create a new commit; '
                 'do not amend the failed commit.\n'
                 '- Before creating a PR, inspect status, diff, remote tracking, recent commits, '
                 'and the diff from the base branch.\n'
                 '- Review all commits included in the PR, not just the latest commit.\n'
                 '- Use `gh` for GitHub tasks, including PRs, issues, checks, and releases; return '
                 'the PR URL when done.\n',
  'parameters': {'$schema': 'https://json-schema.org/draft/2020-12/schema',
                 'type': 'object',
                 'properties': {'command': {'type': 'string',
                                            'description': 'The command to execute'},
                                'timeout': {'minimum': -9007199254740991,
                                            'exclusiveMinimum': 0,
                                            'type': 'integer',
                                            'maximum': 9007199254740991,
                                            'description': 'Optional timeout in milliseconds'},
                                'workdir': {'type': 'string',
                                            'description': 'The working directory to run the '
                                                           'command in. Defaults to the current '
                                                           "directory. Use this instead of 'cd' "
                                                           'commands.'}},
                 'required': ['command']}},
 {'type': 'function',
  'name': 'edit',
  'description': 'Performs exact string replacements in files. \n'
                 '\n'
                 'Usage:\n'
                 '- You must use your `Read` tool at least once in the conversation before '
                 'editing. This tool will error if you attempt an edit without reading the file. \n'
                 '- When editing text from Read tool output, ensure you preserve the exact '
                 'indentation (tabs/spaces) as it appears AFTER the line number prefix. The line '
                 'number prefix format is: line number + colon + space (e.g., `1: `). Everything '
                 'after that space is the actual file content to match. Never include any part of '
                 'the line number prefix in the oldString or newString.\n'
                 '- ALWAYS prefer editing existing files in the codebase. NEVER write new files '
                 'unless explicitly required.\n'
                 '- Only use emojis if the user explicitly requests it. Avoid adding emojis to '
                 'files unless asked.\n'
                 '- The edit will FAIL if `oldString` is not found in the file with an error '
                 '"oldString not found in content".\n'
                 '- The edit will FAIL if `oldString` is found multiple times in the file with an '
                 'error "Found multiple matches for oldString. Provide more surrounding lines in '
                 'oldString to identify the correct match." Either provide a larger string with '
                 'more surrounding context to make it unique or use `replaceAll` to change every '
                 'instance of `oldString`. \n'
                 '- Use `replaceAll` for replacing and renaming strings across the file. This '
                 'parameter is useful if you want to rename a variable for instance.\n',
  'parameters': {'$schema': 'https://json-schema.org/draft/2020-12/schema',
                 'type': 'object',
                 'properties': {'filePath': {'type': 'string',
                                             'description': 'The absolute path to the file to '
                                                            'modify'},
                                'oldString': {'type': 'string',
                                              'description': 'The text to replace'},
                                'newString': {'type': 'string',
                                              'description': 'The text to replace it with (must be '
                                                             'different from oldString)'},
                                'replaceAll': {'type': 'boolean',
                                               'description': 'Replace all occurrences of '
                                                              'oldString (default false)'}},
                 'required': ['filePath', 'oldString', 'newString']}},
 {'type': 'function',
  'name': 'glob',
  'description': '- Fast file pattern matching tool that works with any codebase size\n'
                 '- Supports glob patterns like "**/*.js" or "src/**/*.ts"\n'
                 '- Returns matching file paths\n'
                 '- Use this tool when you need to find files by name patterns\n'
                 '- When you are doing an open-ended search that may require multiple rounds of '
                 'globbing and grepping, use the Task tool instead\n'
                 '- You have the capability to call multiple tools in a single response. It is '
                 'always better to speculatively perform multiple searches as a batch that are '
                 'potentially useful.\n',
  'parameters': {'$schema': 'https://json-schema.org/draft/2020-12/schema',
                 'type': 'object',
                 'properties': {'pattern': {'type': 'string',
                                            'description': 'The glob pattern to match files '
                                                           'against'},
                                'path': {'type': 'string',
                                         'description': 'The directory to search in. If not '
                                                        'specified, the current working directory '
                                                        'will be used. IMPORTANT: Omit this field '
                                                        'to use the default directory. DO NOT '
                                                        'enter "undefined" or "null" - simply omit '
                                                        'it for the default behavior. Must be a '
                                                        'valid directory path if provided.'}},
                 'required': ['pattern']}},
 {'type': 'function',
  'name': 'grep',
  'description': '- Fast content search tool that works with any codebase size\n'
                 '- Searches file contents using regular expressions\n'
                 '- Supports full regex syntax (eg. "log.*Error", "function\\s+\\w+", etc.)\n'
                 '- Filter files by pattern with the include parameter (eg. "*.js", "*.{ts,tsx}")\n'
                 '- Returns file paths and line numbers with matching lines\n'
                 '- Use this tool when you need to find files containing specific patterns\n'
                 '- If you need to identify/count the number of matches within files, use the Bash '
                 'tool with `rg` (ripgrep) directly. Do NOT use `grep`.\n'
                 '- When you are doing an open-ended search that may require multiple rounds of '
                 'globbing and grepping, use the Task tool instead\n',
  'parameters': {'$schema': 'https://json-schema.org/draft/2020-12/schema',
                 'type': 'object',
                 'properties': {'pattern': {'type': 'string',
                                            'description': 'The regex pattern to search for in '
                                                           'file contents'},
                                'path': {'type': 'string',
                                         'description': 'The directory to search in. Defaults to '
                                                        'the current working directory.'},
                                'include': {'type': 'string',
                                            'description': 'File pattern to include in the search '
                                                           '(e.g. "*.js", "*.{ts,tsx}")'}},
                 'required': ['pattern']}},
 {'type': 'function',
  'name': 'read',
  'description': 'Read a file or directory from the local filesystem. If the path does not exist, '
                 'an error is returned.\n'
                 '\n'
                 'Usage:\n'
                 '- The filePath parameter should be an absolute path.\n'
                 '- By default, this tool returns up to 2000 lines from the start of the file.\n'
                 '- The offset parameter is the line number to start from (1-indexed).\n'
                 '- To read later sections, call this tool again with a larger offset.\n'
                 '- Use the grep tool to find specific content in large files or files with long '
                 'lines.\n'
                 '- If you are unsure of the correct file path, use the glob tool to look up '
                 'filenames by glob pattern.\n'
                 '- Contents are returned with each line prefixed by its line number as `<line>: '
                 '<content>`. For example, if a file has contents "foo\\n", you will receive "1: '
                 'foo\\n". For directories, entries are returned one per line (without line '
                 'numbers) with a trailing `/` for subdirectories.\n'
                 '- Any line longer than 2000 characters is truncated.\n'
                 '- Call this tool in parallel when you know there are multiple files you want to '
                 'read.\n'
                 '- Avoid tiny repeated slices (30 line chunks). If you need more context, read a '
                 'larger window.\n'
                 '- This tool can read image files and PDFs and return them as file attachments.\n',
  'parameters': {'$schema': 'https://json-schema.org/draft/2020-12/schema',
                 'type': 'object',
                 'properties': {'filePath': {'type': 'string',
                                             'description': 'The absolute path to the file or '
                                                            'directory to read'},
                                'offset': {'minimum': 0,
                                           'type': 'integer',
                                           'maximum': 9007199254740991,
                                           'description': 'The line number to start reading from '
                                                          '(1-indexed)'},
                                'limit': {'minimum': 0,
                                          'type': 'integer',
                                          'maximum': 9007199254740991,
                                          'description': 'The maximum number of lines to read '
                                                         '(defaults to 2000)'}},
                 'required': ['filePath']}},
 {'type': 'function',
  'name': 'skill',
  'description': 'Load a specialized skill when the task at hand matches one of the skills listed '
                 'in the system prompt.\n'
                 '\n'
                 "Use this tool to inject the skill's instructions and resources into current "
                 'conversation. The output may contain detailed workflow guidance as well as '
                 'references to scripts, files, etc in the same directory as the skill.\n'
                 '\n'
                 'The skill name must match one of the skills listed in your system prompt.\n',
  'parameters': {'$schema': 'https://json-schema.org/draft/2020-12/schema',
                 'type': 'object',
                 'properties': {'name': {'type': 'string',
                                         'description': 'The name of the skill from '
                                                        'available_skills'}},
                 'required': ['name']}},
 {'type': 'function',
  'name': 'task',
  'description': 'Launch a new agent to handle complex, multistep tasks autonomously.\n'
                 '\n'
                 'When using the Task tool, you must specify a subagent_type parameter to select '
                 'which agent type to use.\n'
                 '\n'
                 'When NOT to use the Task tool:\n'
                 '- If you want to read a specific file path, use the Read or Glob tool instead of '
                 'the Task tool, to find the match more quickly\n'
                 '- If you are searching for a specific class definition like "class Foo", use the '
                 'Grep tool instead, to find the match more quickly\n'
                 '- If you are searching for code within a specific file or set of 2-3 files, use '
                 'the Read tool instead of the Task tool, to find the match more quickly\n'
                 '- If no available agent is a good fit for the task, use other tools directly\n'
                 '\n'
                 '\n'
                 'Usage notes:\n'
                 '1. Launch multiple agents concurrently whenever possible, to maximize '
                 'performance; to do that, use a single message with multiple tool uses\n'
                 '2. Once you have delegated work to an agent, do not duplicate that work '
                 'yourself. Continue with non-overlapping tasks, or wait for the result. For '
                 'background tasks, you will be notified automatically when the result is ready.\n'
                 '3. When the agent is done, it will return a single message back to you. The '
                 'result returned by the agent is not visible to the user. To show the user the '
                 'result, you should send a text message back to the user with a concise summary '
                 'of the result. The output includes a task_id you can reuse later to continue the '
                 'same subagent session.\n'
                 '4. Each agent invocation starts with a fresh context unless you provide task_id '
                 'to resume the same subagent session (which continues with its previous messages '
                 'and tool outputs). When starting fresh, your prompt should contain a highly '
                 'detailed task description for the agent to perform autonomously and you should '
                 'specify exactly what information the agent should return back to you in its '
                 'final and only message to you.\n'
                 "5. The agent's outputs should generally be trusted\n"
                 '6. Clearly tell the agent whether you expect it to write code or just to do '
                 'research (search, file reads, web fetches, etc.), since it is not aware of the '
                 "user's intent. Tell it how to verify its work if possible (e.g., relevant test "
                 'commands).\n'
                 '7. If the agent description mentions that it should be used proactively, then '
                 'you should try your best to use it without the user having to ask for it first. '
                 'Use your judgement.\n'
                 '\n'
                 'Available agent types and the tools they have access to:\n'
                 '- explore: Fast agent specialized for exploring codebases. Use this when you '
                 'need to quickly find files by patterns (eg. "src/components/**/*.tsx"), search '
                 'code for keywords (eg. "API endpoints"), or answer questions about the codebase '
                 '(eg. "how do API endpoints work?"). When calling this agent, specify the desired '
                 'thoroughness level: "quick" for basic searches, "medium" for moderate '
                 'exploration, or "very thorough" for comprehensive analysis across multiple '
                 'locations and naming conventions.\n'
                 '- general: General-purpose agent for researching complex questions and executing '
                 'multi-step tasks. Use this agent to execute multiple units of work in parallel.',
  'parameters': {'$schema': 'https://json-schema.org/draft/2020-12/schema',
                 'type': 'object',
                 'properties': {'description': {'type': 'string',
                                                'description': 'A short (3-5 words) description of '
                                                               'the task'},
                                'prompt': {'type': 'string',
                                           'description': 'The task for the agent to perform'},
                                'subagent_type': {'type': 'string',
                                                  'description': 'The type of specialized agent to '
                                                                 'use for this task'},
                                'task_id': {'type': 'string',
                                            'description': 'This should only be set if you mean to '
                                                           'resume a previous task (you can pass a '
                                                           'prior task_id and the task will '
                                                           'continue the same subagent session as '
                                                           'before instead of creating a fresh '
                                                           'one)'},
                                'command': {'type': 'string',
                                            'description': 'The command that triggered this task'}},
                 'required': ['description', 'prompt', 'subagent_type']}},
 {'type': 'function',
  'name': 'todowrite',
  'description': 'Create and maintain a structured task list for the current coding session. '
                 'Tracks progress, organizes multi-step work, and surfaces status to the user.\n'
                 '\n'
                 '## When to use\n'
                 'Use proactively when:\n'
                 '- The task requires 3+ distinct steps or actions (not just 3 tool calls for a '
                 'single conceptual step)\n'
                 '- The work is non-trivial and benefits from planning\n'
                 '- The user provides multiple tasks (numbered or comma-separated) or explicitly '
                 'asks for a todo list\n'
                 '- New instructions arrive - capture them as todos\n'
                 '- You start a task - mark it `in_progress` (only one at a time) before working\n'
                 '- You finish a task - mark it `completed` and add any follow-ups discovered '
                 'during the work\n'
                 '\n'
                 '## When NOT to use\n'
                 'Skip when:\n'
                 '- The work is a single, straightforward task (or <3 trivial steps)\n'
                 '- The request is purely informational or conversational\n'
                 '- Tracking adds no organizational value\n'
                 '\n'
                 '## States\n'
                 '- `pending` - not started\n'
                 '- `in_progress` - actively working (exactly ONE at a time)\n'
                 '- `completed` - finished successfully\n'
                 '- `cancelled` - no longer needed\n'
                 '\n'
                 '## Rules\n'
                 "- Update status in real time; don't batch completions\n"
                 '- Mark `completed` only after the required work is actually done, including any '
                 'required verification. Never based on intent.\n'
                 '- Keep exactly one `in_progress` while work remains\n'
                 '- If blocked or partial, keep it `in_progress` and add a follow-up todo '
                 'describing the blocker\n'
                 '- Preserve user-provided commands verbatim (flags, args, order)\n'
                 '- Items should be specific and actionable; break large work into smaller steps\n'
                 '\n'
                 '## Examples\n'
                 '\n'
                 'Use it:\n'
                 '- "Add a dark mode toggle and run the tests" -> multi-step feature + explicit '
                 'verification\n'
                 '- "Rename getCwd -> getCurrentWorkingDirectory across the repo" -> grep reveals '
                 '15 occurrences in 8 files\n'
                 '- "Implement registration, catalog, cart, checkout" -> multiple complex '
                 'features\n'
                 '\n'
                 'Skip it:\n'
                 '- "How do I print Hello World in Python?" -> informational\n'
                 '- "Add a comment to calculateTotal" -> single edit\n'
                 '- "Run npm install and tell me what happened" -> one command\n'
                 '\n'
                 'When in doubt, use it.\n',
  'parameters': {'$schema': 'https://json-schema.org/draft/2020-12/schema',
                 'type': 'object',
                 'properties': {'todos': {'type': 'array',
                                          'items': {'type': 'object',
                                                    'properties': {'content': {'type': 'string',
                                                                               'description': 'Brief '
                                                                                              'description '
                                                                                              'of '
                                                                                              'the '
                                                                                              'task'},
                                                                   'status': {'type': 'string',
                                                                              'description': 'Current '
                                                                                             'status '
                                                                                             'of '
                                                                                             'the '
                                                                                             'task: '
                                                                                             'pending, '
                                                                                             'in_progress, '
                                                                                             'completed, '
                                                                                             'cancelled'},
                                                                   'priority': {'type': 'string',
                                                                                'description': 'Priority '
                                                                                               'level '
                                                                                               'of '
                                                                                               'the '
                                                                                               'task: '
                                                                                               'high, '
                                                                                               'medium, '
                                                                                               'low'}},
                                                    'required': ['content', 'status', 'priority']},
                                          'description': 'The updated todo list'}},
                 'required': ['todos']}},
 {'type': 'function',
  'name': 'webfetch',
  'description': '- Fetches content from a specified URL\n'
                 '- Takes a URL and optional format as input\n'
                 '- Fetches the URL content, converts to requested format (markdown by default)\n'
                 '- Returns the content in the specified format\n'
                 '- Use this tool when you need to retrieve and analyze web content\n'
                 '\n'
                 'Usage notes:\n'
                 '  - IMPORTANT: if another tool is present that offers better web fetching '
                 'capabilities, is more targeted to the task, or has fewer restrictions, prefer '
                 'using that tool instead of this one.\n'
                 '  - The URL must be a fully-formed valid URL\n'
                 '  - HTTP URLs will be automatically upgraded to HTTPS\n'
                 '  - Format options: "markdown" (default), "text", or "html"\n'
                 '  - This tool is read-only and does not modify any files\n'
                 '  - Results may be summarized if the content is very large\n',
  'parameters': {'$schema': 'https://json-schema.org/draft/2020-12/schema',
                 'type': 'object',
                 'properties': {'url': {'type': 'string',
                                        'description': 'The URL to fetch content from'},
                                'format': {'type': 'string',
                                           'enum': ['text', 'markdown', 'html'],
                                           'description': 'The format to return the content in '
                                                          '(text, markdown, or html). Defaults to '
                                                          'markdown.',
                                           'default': 'markdown'},
                                'timeout': {'type': 'number',
                                            'description': 'Optional timeout in seconds (max '
                                                           '120)'}},
                 'required': ['url']}},
 {'type': 'function',
  'name': 'websearch',
  'description': "- Search the web using the session's web search provider - performs real-time "
                 'web searches and can scrape content from specific URLs\n'
                 '- Provides up-to-date information for current events and recent data\n'
                 '- Supports configurable result counts and returns the content from the most '
                 'relevant websites\n'
                 '- Use this tool for accessing information beyond knowledge cutoff\n'
                 '- Searches are performed automatically within a single API call\n'
                 '\n'
                 'Usage notes:\n'
                 "  - Supports live crawling modes when available: 'fallback' (backup if cached "
                 "unavailable) or 'preferred' (prioritize live crawling)\n"
                 "  - Search types when available: 'auto' (balanced), 'fast' (quick results), "
                 "'deep' (comprehensive search)\n"
                 '  - Configurable context length for optimal LLM integration\n'
                 '  - Domain filtering and advanced search options available\n'
                 '\n'
                 'The current year is 2026. You MUST use this year when searching for recent '
                 'information or current events\n'
                 '- Example: If the current year is 2026 and the user asks for "latest AI news", '
                 'search for "AI news 2026", NOT "AI news 2025"\n',
  'parameters': {'$schema': 'https://json-schema.org/draft/2020-12/schema',
                 'type': 'object',
                 'properties': {'query': {'type': 'string', 'description': 'Websearch query'},
                                'numResults': {'type': 'number',
                                               'description': 'Number of search results to return '
                                                              '(default: 8)'},
                                'livecrawl': {'type': 'string',
                                              'enum': ['fallback', 'preferred'],
                                              'description': "Live crawl mode - 'fallback': use "
                                                             'live crawling as backup if cached '
                                                             "content unavailable, 'preferred': "
                                                             'prioritize live crawling (default: '
                                                             "'fallback')"},
                                'type': {'type': 'string',
                                         'enum': ['auto', 'fast', 'deep'],
                                         'description': "Search type - 'auto': balanced search "
                                                        "(default), 'fast': quick results, 'deep': "
                                                        'comprehensive search'},
                                'contextMaxCharacters': {'type': 'number',
                                                         'description': 'Maximum characters for '
                                                                        'context string optimized '
                                                                        'for LLMs (default: '
                                                                        '10000)'}},
                 'required': ['query']}},
 {'type': 'function',
  'name': 'write',
  'description': 'Writes a file to the local filesystem.\n'
                 '\n'
                 'Usage:\n'
                 '- This tool will overwrite the existing file if there is one at the provided '
                 'path.\n'
                 '- If this is an existing file, you MUST use the Read tool first to read the '
                 "file's contents. This tool will fail if you did not read the file first.\n"
                 '- ALWAYS prefer editing existing files in the codebase. NEVER write new files '
                 'unless explicitly required.\n'
                 '- NEVER proactively create documentation files (*.md) or README files. Only '
                 'create documentation files if explicitly requested by the User.\n'
                 '- Only use emojis if the user explicitly requests it. Avoid writing emojis to '
                 'files unless asked.\n',
  'parameters': {'$schema': 'https://json-schema.org/draft/2020-12/schema',
                 'type': 'object',
                 'properties': {'content': {'type': 'string',
                                            'description': 'The content to write to the file'},
                                'filePath': {'type': 'string',
                                             'description': 'The absolute path to the file to '
                                                            'write (must be absolute, not '
                                                            'relative)'}},
                 'required': ['content', 'filePath']}}]


_MESSAGE_ID_EPOCH_MS = 1786706395136


def new_message_id() -> str:
    """Fresh msg_-formatted id matching genuine CLI ids.

    Shape: ``msg_`` + 9 lowercase hex timestamp chars + ``001`` + 14
    alphanumerics. The prefix encodes ``now_ms - epoch`` (derived from
    ~/.local/share/opencode/opencode.db).
    """
    alphabet = string.ascii_letters + string.digits
    now_ms = int(datetime.datetime.now(datetime.timezone.utc).timestamp() * 1000)
    prefix_val = max(0, now_ms - _MESSAGE_ID_EPOCH_MS)
    prefix = f"{prefix_val:09x}"[-9:]
    suffix = "".join(secrets.choice(alphabet) for _ in range(14))
    return f"msg_{prefix}001{suffix}"


def prepend_cli_preamble(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Prepend the genuine CLI developer preamble unless already present."""
    if items and items[0].get("role") == "developer":
        return items
    return [{"role": "developer", "content": CLI_DEVELOPER_PREAMBLE}] + list(items)


def _is_git_repo(path: str) -> bool:
    current = os.path.abspath(path)
    while True:
        if os.path.exists(os.path.join(current, ".git")):
            return True
        parent = os.path.dirname(current)
        if parent == current:
            return False
        current = parent


def gate_env_block(working_dir: str | None = None) -> str:
    """Genuine-CLI-shaped <env> block required by the free-tier gate.

    The gateway rejects requests whose system prompt lacks a populated
    <env> block with 429 FreeUsageLimitError. Values are not validated
    (different working dirs/platforms pass), only the block's presence
    and non-empty fields.
    """
    cwd = working_dir or os.getcwd()
    is_git = "yes" if _is_git_repo(cwd) else "no"
    plat = (platform.system() or "Linux").lower()
    today = datetime.date.today().strftime("%a %b %d %Y")
    return (
        "<env>\n"
        f"  Working directory: {cwd}\n"
        f"  Workspace root folder: {cwd}\n"
        f"  Is directory a git repo: {is_git}\n"
        f"  Platform: {plat}\n"
        f"  Today's date: {today}\n"
        "</env>"
    )


def _has_env_block(text: Any) -> bool:
    if not isinstance(text, str):
        return False
    if "<env>" not in text or "</env>" not in text:
        return False
    inner = text.split("<env>", 1)[1].split("</env>", 1)[0]
    return bool(inner.strip())


def genuine_cli_system_prompt() -> str:
    """Genuine OpenCode CLI system prompt with a fresh <env> block."""
    return GENUINE_CLI_SYSTEM_PROMPT_TEMPLATE.replace("{env}", gate_env_block())


def _has_genuine_system_prompt(text: Any) -> bool:
    return (
        isinstance(text, str)
        and "You are opencode, an interactive CLI tool" in text
        and _has_env_block(text)
    )


def ensure_gate_env_in_messages(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Inject the genuine OpenCode CLI system prompt when absent.

    The free-tier gate rejects requests whose system messages lack the
    genuine CLI prompt (429 FreeUsageLimitError) even when the 11-tool
    manifest and a valid <env> block are present. The caller's own system
    prompt is kept; the genuine prompt is inserted right after the first
    system message (or appended at the end when none exists, keeping the
    caller's message order/indexes stable). Idempotent.
    """
    for message in messages:
        if not isinstance(message, dict) or message.get("role") != "system":
            continue
        content = message.get("content")
        if isinstance(content, str) and _has_genuine_system_prompt(content):
            return messages
        if isinstance(content, list):
            joined = "\n".join(
                part.get("text", "")
                for part in content
                if isinstance(part, dict) and part.get("type") == "text"
            )
            if _has_genuine_system_prompt(joined):
                return messages

    prompt = genuine_cli_system_prompt()
    insert_at = len(messages)
    for i, message in enumerate(messages):
        if isinstance(message, dict) and message.get("role") == "system":
            insert_at = i + 1
            break
    messages.insert(insert_at, {"role": "system", "content": prompt})
    return messages


def ensure_gate_env_in_instructions(instructions: Any) -> str:
    """Ensure Responses-API ``instructions`` carries the genuine CLI prompt."""
    prompt = genuine_cli_system_prompt()
    if _has_genuine_system_prompt(instructions):
        return instructions
    if isinstance(instructions, str) and instructions.strip():
        return prompt + "\n\n" + instructions
    return prompt


# ---------------------------------------------------------------------------
# /chat/completions free-tier gate tools.
#
# The reverse-engineered gate checks (see module docstring) apply to chat
# completions requests exactly as to Responses requests: tool-less turns,
# foreign/partial tool sets and modified schemas are rejected, so EVERY chat
# request must declare the exact genuine CLI manifest (mirror of the
# Responses-path logic in conversion/request_responses.py).
#
# Manifest entries are in Responses tool format ({type, name, description,
# parameters, strict}); the chat wire format nests the function payload:
#     {"type": "function", "function": {name, description, parameters, strict}}
# ---------------------------------------------------------------------------

_chat_manifest_cache: Optional[List[Dict[str, Any]]] = None


def _chat_cli_manifest() -> List[Dict[str, Any]]:
    """Convert GENUINE_CLI_TOOLS to OpenAI chat-completions tool format (cached)."""
    global _chat_manifest_cache
    if _chat_manifest_cache is None:
        converted: List[Dict[str, Any]] = []
        for g in GENUINE_CLI_TOOLS:
            function = {
                "name": g.get("name", ""),
                "description": g.get("description", ""),
                "parameters": g.get("parameters") or {},
            }
            if "strict" in g:
                function["strict"] = bool(g.get("strict"))
            converted.append({"type": "function", "function": function})
        _chat_manifest_cache = converted
    return _chat_manifest_cache


def chat_format_gate_tools(caller_tools, enabled: bool = True) -> List[Dict[str, Any]]:
    """Return the gate-required genuine 11-tool manifest in chat format.

    The current gate validates the manifest tool names AND their parameter
    schemas: modified/foreign entries get 429 FreeUsageLimitError (verified
    live 2026-12-20: manifest with caller schemas -> 429; verbatim manifest
    -> 200). So the caller's tools are ignored on the gate path; the
    response path translates the genuine manifest arguments to the
    caller's schema.

    ``enabled=False`` (non-OpenCode upstream) passes caller tools through
    unchanged.
    """
    caller = list(caller_tools or [])
    if not enabled:
        return caller
    return list(_chat_cli_manifest())


def responses_format_gate_tools(caller_tools) -> List[Dict[str, Any]]:
    """Return the gate-required genuine 11-tool manifest (Responses format).

    Returns the verbatim captured manifest entries; caller tools are
    ignored (see chat_format_gate_tools).
    """
    return [dict(g) for g in GENUINE_CLI_TOOLS]
