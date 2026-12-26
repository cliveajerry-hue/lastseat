// Mostly GET /events/{id}/seats with a few bookings, for a fixed time after a warm-up.
import http from 'k6/http';
import { Counter } from 'k6/metrics';

const seed = JSON.parse(open(__ENV.SEED_FILE));
const cacheHeader = new Counter('x_cache');
const load = { executor: 'constant-vus', vus: seed.users.length, gracefulStop: '60s' };

export const options = {
  discardResponseBodies: true,
  scenarios: {
    warmup: { ...load, duration: `${__ENV.WARMUP_SECONDS}s` },
    // gracefulStop lets started requests finish, so no booking is cut off halfway.
    measure: {
      ...load,
      startTime: `${__ENV.WARMUP_SECONDS}s`,
      duration: `${__ENV.MEASURE_SECONDS}s`,
    },
  },
};

function send(name, method, path, body = null) {
  const { token } = seed.users[(__VU - 1) % seed.users.length];
  const response = http.request(method, `${__ENV.BASE_URL}${path}`, body, {
    headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json' },
    tags: { name },
    responseType: name === 'bookings' ? 'text' : 'none',
  });
  cacheHeader.add(1, { name, result: response.headers['X-Cache'] || 'none' });
  return response;
}

export default function () {
  if (Math.random() * 100 >= Number(__ENV.BOOKING_PERCENT)) {
    send('reads', 'GET', `/events/${seed.event_id}/seats`);
    return;
  }
  const seat_id = seed.seat_ids[Math.floor(Math.random() * seed.seat_ids.length)];
  const booking = send('bookings', 'POST', '/bookings', JSON.stringify({ seat_id }));
  // Cancelled at once, so the event never sells out and bookings keep clearing the cache.
  if (booking.status === 201) {
    send('cancels', 'DELETE', `/bookings/${booking.json('id')}`);
  }
}
