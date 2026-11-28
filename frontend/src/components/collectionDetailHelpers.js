export const COMPLETION_PAGE_SIZE = 50;

export function completionPercent(song) {
  return song?.avg_completion == null ? 0 : Math.round(song.avg_completion);
}

export function songSearchParams(search, page) {
  return {
    page: String(page),
    page_size: String(COMPLETION_PAGE_SIZE),
    sort_by: "title",
    summary: "true",
    ...(search.trim() ? { search: search.trim() } : {}),
  };
}

const songCount = (n) => `${n} song${n === 1 ? "" : "s"}`;

/** Explain how the phone's copy differs before re-sharing, so the user picks which to keep. */
export function reshareConflictText(conflict) {
  const desk = conflict?.desktop ?? {};
  const phone = conflict?.phone ?? {};
  if (phone.deleted) return `The phone deleted this playlist while it was not synced. Sharing again brings back the desktop copy ("${desk.name}", ${songCount(desk.songs)}).`;
  const name = phone.name && phone.name !== desk.name ? ` and renamed it "${phone.name}"` : "";
  return `The phone changed this playlist while it was not synced${name}. Desktop: ${songCount(desk.songs)}. Phone: ${songCount(phone.songs)}. Which copy should both keep?`;
}
