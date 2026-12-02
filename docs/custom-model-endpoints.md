# Custom OpenAI-compatible model endpoints

Use `provider: "chat"` for a gateway or self-hosted server that implements the OpenAI Chat Completions API. This changes where Trading-R1 sends model requests, not where it fetches market data or web results.

## Set up a model profile

1. Copy the [example `.providers.json`](../.providers.json) to `~/.trading-r1/providers.json` (or `$TR1_HOME/providers.json` if set). If you already have that file, merge the entries you want into its `profiles` object instead of overwriting it. Keep `gpt-ocr` only if you want a custom OCR endpoint. The repo example is not loaded automatically. To use a file elsewhere, set `TR1_PROVIDERS_CONFIG` to its absolute path.
2. Replace `https://gateway.example/v1` with the gateway's API base URL and `your-model-id` with the model ID it serves. Use the base URL, not the full `/chat/completions` path.
3. Set `GATEWAY_API_KEY` in the backend's environment or save it with the secret store:

   ```sh
   trading-r1 secrets set GATEWAY_API_KEY
   trading-r1 --profile my-gateway
   ```

Keep actual keys out of JSON and Git. The `api_key_env` field names the credential; it does not contain the key. Use a credential issued for that endpoint. A profile that extends a hosted profile can inherit its key settings even when you change the URL, so use a standalone profile like the example.

If the terminal attaches to a separately running backend, that backend must also be able to see the profile file and credential. Set environment overrides where the backend starts, not just in the terminal that attaches to it.

## Compatibility and overrides

- The research agent needs Chat Completions with streaming and function tool calls. The web reader needs structured output using `response_format` with JSON Schema. The example uses the same profile for both; set `reader_profile` to another configured profile if the gateway cannot do structured output.
- A successful model readiness check does not confirm tool calling or structured output. To verify both, try a research question that requires a tool call and reading a web page.
- `TR1_MY_GATEWAY_BASE_URL`, `TR1_MY_GATEWAY_MODEL`, `TR1_MY_GATEWAY_API_KEY`, and `TR1_MY_GATEWAY_REASONING_EFFORT` override the example profile's file settings for the process. Profile names are uppercased and hyphens become underscores.
- The configured gateway receives the prompts and tool results used in model requests. Only send data you are allowed to share with it.

## Session headers

Some gateways require a stable conversation ID on each request. Set `session_header` to the header name, and qua sends the active session ID, or a per-run ID when the run has no session. Use `headers` for fixed extra headers; if both name the same header, `session_header` wins.

OpenCode Go is an OpenAI-compatible endpoint that requires a Console API key and an `x-opencode-session` header:

```yaml
profiles:
  opencode-go:
    provider: chat
    base_url: https://opencode.ai/inference/go/openai/v1
    model: deepseek-v4.1-flash
    api_key_env: OPENCODE_API_KEY
    reader_profile: opencode-go
    context_window: 262144
    session_header: x-opencode-session
```

## Separate hosted analyst models

Define hosted model profiles in `profiles` inside [qua.example.yaml](../qua.example.yaml) and select them under `saas`, or point both API and worker processes at a standalone JSON file via [providers.example.json](qua-saas/providers.example.json):

```dotenv
TR1_PROVIDERS_CONFIG=/path/to/your/providers.json
QUA_SAAS_MODEL_PROFILE=research-analyst
QUA_SAAS_READER_PROFILE=web-reader
```

- Use `provider: "chat"` for OpenAI-compatible gateways (OpenRouter `https://openrouter.ai/api/v1`, or Gemini compatibility `https://generativelanguage.googleapis.com/v1beta/openai/`), and `provider: "gemini"` for direct Gemini API calls.
- Put secrets in `.env` or environment variables and reference them with `api_key_env`; hosted runs copy only credentials referenced by the selected config and ignore ambient `~/.trading-r1/providers.json`.
- Missing config files or unknown profile names fail explicitly.

Wiki news ingestion defaults to Foreks news and its news sitemap, Bloomberg HT, AA Ekonomi, OilPrice and CNBC-e. The catalyst radar curates those items on `wiki_radar_cron` and is exposed to research runs as `data.market.news_radar`. Set `QUA_SAAS_WIKI_RADAR_MODEL_PROFILE` or `saas.wiki_radar_model_profile` to use a separate model for curation; null uses `wiki_model_profile`.

## PDF OCR uses a separate endpoint

`trading-r1 docs add` uses the separate `gpt-ocr` entry in the [example `.providers.json`](../.providers.json). To use a custom OCR service, keep `provider` and `role` as shown, replace `https://ocr.example/v1` with the service's API base URL, and set `model` to a PDF-capable model it serves. Then store its own key and import a PDF:

```sh
trading-r1 secrets set TR1_GPT_OCR_API_KEY
trading-r1 docs add report.pdf
```

`TR1_GPT_OCR_BASE_URL`, `TR1_GPT_OCR_MODEL`, and `TR1_GPT_OCR_API_KEY` can also be set in the environment. To use OpenAI instead, leave out the example `gpt-ocr` entry and omit the OCR overrides. The built-in profile uses `gpt-6.1-luna` and `OPENAI_API_KEY`.

The OCR endpoint must support the OpenAI Responses API with inline PDF input and strict JSON-schema output. Chat Completions support alone is not enough. The entire PDF is sent on first import; an identical file reuses the saved local transcript.
