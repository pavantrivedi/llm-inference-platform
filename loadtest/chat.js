// k6 load test for the gateway. The thresholds are the pass/fail SLO for CI:
// if p95 latency or the error rate goes over budget, k6 exits non-zero and the
// pipeline fails.
//
//   BASE_URL=http://127.0.0.1:8080 API_KEY=... k6 run loadtest/chat.js
import http from "k6/http";
import { check } from "k6";
import { Trend } from "k6/metrics";

const BASE_URL = __ENV.BASE_URL || "http://127.0.0.1:8080";
const API_KEY = __ENV.API_KEY;

const completionTokens = new Trend("completion_tokens");

export const options = {
  scenarios: {
    steady: {
      executor: "constant-vus",
      vus: Number(__ENV.VUS || 4),
      duration: __ENV.DURATION || "60s",
    },
  },
  thresholds: {
    // CPU-only runner and a 0.5B model: generous, but still a real gate.
    http_req_failed: ["rate<0.01"],
    "http_req_duration{expected_response:true}": ["p(95)<20000"],
    checks: ["rate>0.99"],
  },
  summaryTrendStats: ["avg", "med", "p(90)", "p(95)", "max"],
};

const prompts = [
  "Explain what a Kubernetes readiness probe is in one sentence.",
  "Name one benefit of infrastructure as code.",
  "What does an SLO error budget measure? One sentence.",
  "Give one reason to pin container image tags.",
];

export default function () {
  const prompt = prompts[Math.floor(Math.random() * prompts.length)];
  const res = http.post(
    `${BASE_URL}/v1/chat/completions`,
    JSON.stringify({
      messages: [{ role: "user", content: prompt }],
      max_tokens: 32,
      temperature: 0,
    }),
    {
      headers: { "Content-Type": "application/json", Authorization: `Bearer ${API_KEY}` },
      timeout: "120s",
    },
  );

  const ok = check(res, {
    "status is 200": (r) => r.status === 200,
    "has an answer": (r) => r.status === 200 && r.json("choices.0.message.content").length > 0,
  });
  if (ok) completionTokens.add(res.json("usage.completion_tokens"));
}
