/**
 * Song order for "Play now": the chosen song moves to the front. Returns null when it is
 * already first (nothing to reorder) or not in the queue.
 */
export function promoteOrder(queue, songId) {
  const order = queue.map((item) => item.song_id).filter((id) => id != null);
  const idx = order.indexOf(songId);
  if (idx < 0) return undefined;
  if (idx === 0) return null;
  order.splice(idx, 1);
  order.unshift(songId);
  return order;
}
