#!/usr/bin/env bash
# Functional checks against a running gateway: auth is enforced, the model
# answers, and the telemetry the SLOs depend on is being produced.
set -euo pipefail

BASE_URL="${BASE_URL:-http://127.0.0.1:8080}"
: "${API_KEY:?set API_KEY}"

fail() { echo "FAIL: $*" >&2; exit 1; }

code=$(curl -s -o /dev/null -w '%{http_code}' "${BASE_URL}/readyz")
[ "${code}" = "200" ] || fail "/readyz returned ${code}"
echo "ok: gateway is ready (model loaded)"

code=$(curl -s -o /dev/null -w '%{http_code}' -X POST "${BASE_URL}/v1/chat/completions" \
  -H 'Content-Type: application/json' -d '{"messages":[{"role":"user","content":"hi"}]}')
[ "${code}" = "401" ] || fail "request without a key returned ${code}, expected 401"
echo "ok: requests without an API key are rejected"

answer=$(curl -fsS -X POST "${BASE_URL}/v1/chat/completions" \
  -H 'Content-Type: application/json' -H "Authorization: Bearer ${API_KEY}" \
  -d '{"messages":[{"role":"user","content":"Reply with one word: what colour is the sky?"}],"max_tokens":16,"temperature":0}')
content=$(echo "${answer}" | jq -r '.choices[0].message.content')
tokens=$(echo "${answer}" | jq -r '.usage.completion_tokens')
[ -n "${content}" ] && [ "${tokens}" -gt 0 ] || fail "empty completion: ${answer}"
echo "ok: model answered (${tokens} tokens): ${content}"

stream=$(curl -fsSN -X POST "${BASE_URL}/v1/chat/completions" \
  -H 'Content-Type: application/json' -H "Authorization: Bearer ${API_KEY}" \
  -d '{"messages":[{"role":"user","content":"Count from one to three."}],"max_tokens":16,"temperature":0,"stream":true}')
grep -q '"delta":{"content":' <<<"${stream}" || fail "stream carried no content: ${stream}"
tail -n 2 <<<"${stream}" | grep -x 'data: \[DONE\]' >/dev/null || fail "stream did not end with [DONE]: ${stream}"
echo "ok: streamed answer arrived as server-sent events and ended with [DONE]"

# Fetch once, then grep the copy: piping curl into `grep -q` under pipefail fails at random,
# because grep exits on the first match and curl dies of SIGPIPE ("Failed writing body").
metrics=$(curl -fsS "${BASE_URL}/metrics")
grep -Eq '^llm_gateway_tokens_total\{kind="completion".*\} [1-9]' <<<"${metrics}" \
  || fail "completion token counter is not increasing"
grep -Eq '^llm_gateway_time_to_first_token_seconds_count\{.*\} [1-9]' <<<"${metrics}" \
  || fail "time-to-first-token was not recorded for the streamed request"
echo "ok: token, latency and time-to-first-token metrics are exported"

echo "smoke test passed"
