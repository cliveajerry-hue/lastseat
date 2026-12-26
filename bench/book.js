// Every virtual user sends one POST /bookings, and all of them start at the same moment.
import http from 'k6/http';
import { sleep } from 'k6';
import { SharedArray } from 'k6/data';

const users = new SharedArray('users', () => JSON.parse(open(__ENV.SEED_FILE)).users);

export const options = {
  scenarios: {
    rush: { executor: 'per-vu-iterations', vus: users.length, iterations: 1, maxDuration: '2m' },
  },
};

// Runs once, after all virtual users exist. The return value goes to every user.
export function setup() {
  return Date.now() + 2000;
}

export default function (startAt) {
  const { token, seat_id } = users[__VU - 1];
  const params = {
    headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json' },
  };
  sleep((startAt - Date.now()) / 1000);
  http.post(`${__ENV.BASE_URL}/bookings`, JSON.stringify({ seat_id }), params);
}
