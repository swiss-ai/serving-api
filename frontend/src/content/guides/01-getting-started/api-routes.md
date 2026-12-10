---
title: "API routes by backend"
description: "Which /v1 routes work on CSCS L1, EPFL RCP and Slurm (OpenTela) models"
date: "October 30 2026"
---

## Which backend serves your request

The first part of the model id decides where a request goes:

| Model id starts with | Backend |
| :- | :- |
| `CSCS-Inference/` | CSCS L1 |
| `RCP-AIaaS/` | EPFL RCP |
| `SwissAI-Research/` or `{username}/` | Slurm (OpenTela) |

## Route support

| Route | CSCS L1 | EPFL RCP | Slurm (OpenTela) |
| :- | :- | :- | :- |
| `/v1/chat/completions` | Yes | Yes | Yes |
| `/v1/completions` | Yes | Yes | Yes |
| `/v1/responses` | Yes | No | Yes |
| `/v1/audio/transcriptions` | No | Audio models | Audio models |
| `/v1/audio/translations` | No | No | Audio models |
| `/v1/embeddings` | No | Embedding models | Embedding models |
| `/v1/rerank` | No | Reranker models | Reranker models |
| `/v1/score` | No | No | Reranker models |
| `/v1/classify` | No | No | Classifier models |
| `/v1/tokenize` | No | No | Yes |
| `/v1/detokenize` | No | No | Yes |

"No" means the backend doesn't serve that route. You get an error with the backend's status code, usually a 404.

For Slurm models, the audio, embedding, rerank, score and classify routes only work if the model was launched for that task. See [model-launch](/guides/01-getting-started/model-launch) to launch one.

## Transcribe an audio file

Audio routes take a file upload rather than JSON:

```bash
curl https://api.swissai.svc.cscs.ch/v1/audio/transcriptions \
  -H "Authorization: Bearer $SWISSAI_RESEARCH_API_KEY" \
  -F model=RCP-AIaaS/openai/whisper-large-v3 \
  -F file=@test.wav
```

```json
{"text":" The quick brown fox jumps over the lazy dog.","usage":{"type":"duration","seconds":4.0}}
```

On EPFL RCP, `response_format` can be `json` or `verbose_json`.

## How requests are forwarded

- **CSCS L1 and EPFL RCP:** we send your request to the same path on the provider, so `/v1/rerank` goes to `/v1/rerank`. We replace your API key with the provider's key and remove the prefix from the model id. These requests are rate limited.
- **Slurm (OpenTela):** we send your request to the vLLM server running the model, with your own API key. The model id stays the same. `/v1/tokenize`, `/v1/detokenize`, `/v1/classify`, `/v1/score` and `/v1/rerank` go to the vLLM paths without `/v1`.

## How long we wait for a reply

- **Not streamed:** up to 5 minutes for the whole reply.
- **Streamed:** up to 5 minutes for the first chunk and between two chunks. A stream that keeps sending has no overall limit.

If your replies take longer than 5 minutes, stream them (`"stream": true`).

Some services, such as our evals service, are allowed to wait longer: they send `X-Request-Timeout: <seconds>` (at most 86400, which is 24 hours), and that value replaces both limits for the request. For any other API key the header is ignored.

## When a stream is cut short

If a streamed reply from `/v1/chat/completions` or `/v1/completions` ends before the model finished, for example because a time limit was reached or the connection broke, the stream does not end with `data: [DONE]`. Instead it ends with:

1. a chunk that sets `finish_reason` to `"error"` for every unfinished choice, and
2. an error event: `{"error": {"type": "upstream_error", "code": "stream_incomplete", "message": "..."}}`.

If the model's server sends its own error event, we don't add a second one, and the stream may still end with `data: [DONE]`. Treat any stream that contains an error event as failed, whatever follows it.

`"error"` is not one of OpenAI's `finish_reason` values (`stop`, `length`, ...), so a client that checks them strictly may fail on that chunk rather than on the error event. Either way, treat the reply as incomplete, not as a finished answer.

## What we don't forward

We only forward the routes in the table above. Other provider and vLLM routes can't be reached through this API, including:

- vLLM's admin routes, such as sleep and wake, weight updates, cache resets and profiling
- `/pooling` and `/tokenizer_info`
- Cohere-style `/v2/rerank` and `/v2/embed`
- `/v1/load_lora_adapter` and `/v1/unload_lora_adapter`
