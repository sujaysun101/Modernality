import http from "k6/http";
import { check, sleep } from "k6";

// Sustained smoke/ramp profile for Modernality API readiness and rate limits.
// Override target via: k6 run -e BASE_URL=https://staging.example.org loadtest/k6_smoke.js
const BASE_URL = __ENV.BASE_URL || "http://127.0.0.1:8080";

export const options = {
  stages: [
    { duration: "30s", target: 25 },
    { duration: "1m", target: 100 },
    { duration: "30s", target: 0 },
  ],
  thresholds: {
    http_req_failed: ["rate<0.01"],
    http_req_duration: ["p(95)<250"],
  },
};

export default function () {
  const health = http.get(`${BASE_URL}/health`);
  check(health, { "health 200": (r) => r.status === 200 });

  const admin = http.get(`${BASE_URL}/api/admin/audit`);
  check(admin, {
    "admin fail-closed (401/429/503)": (r) =>
      r.status === 401 || r.status === 429 || r.status === 503,
  });

  sleep(0.2);
}
