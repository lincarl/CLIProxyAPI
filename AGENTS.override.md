# Fork scope

Read and follow the original [root AGENTS.md](AGENTS.md). Apply the following
scope in addition to those rules throughout this fork.

Prioritize Codex and Anthropic (Claude), including the OpenAI-compatible
endpoints and shared code they depend on. Ignore other provider-only issues
in implementation and review. Do not block or request changes for them
unless they affect these paths or the user explicitly asks.

Keep the full server build, the stock control, the Claude contract and the
separate reminder checks. Use the [weekly selection](fork/weekly/README.md#weekly-go-tests)
in both lanes. Run the full upstream test suite only on explicit request.
