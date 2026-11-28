import { useState, useCallback, useRef } from "react";
import * as api from "../api";
import { useSharedRadio } from "./useRadioState";
import { promoteOrder } from "./queueOrder";

export default function useQueueState(currentSongRef, refreshPlaybackStatus) {
  const [queue, setQueue] = useState([]);
  const [queueRebuilding, setQueueRebuilding] = useState(false);
  const [whyReason, setWhyReason] = useState("");

  const { addToast } = useSharedRadio();

  // "Play now": move the song to the front, then start it. The interrupted song ends as stopped, not skipped.
  const handlePromoteSong = useCallback(async (songId) => {
    const order = promoteOrder(queue, songId);
    if (order === undefined) return;
    try {
      if (order === null) {
        await api.playQueuedNext();
        refreshPlaybackStatus?.();
        return;
      }
      const res = await api.reorderQueue(order);
      if (Array.isArray(res?.queue)) {
        setQueue(res.queue);
      } else {
        const itemMap = {};
        const nonSongItems = queue.filter(item => item.song_id == null);
        queue.forEach(item => { itemMap[item.song_id] = item; });
        const reorderedSongs = order.map(id => itemMap[id]).filter(Boolean);
        const remainingSongs = queue.filter(item => item.song_id != null && !order.includes(item.song_id));
        setQueue([...nonSongItems, ...reorderedSongs, ...remainingSongs]);
      }
      await api.playQueuedNext();
      refreshPlaybackStatus?.();
    } catch (e) {
      addToast("Failed to play that song now", "error");
    }
  }, [queue, addToast, setQueue, refreshPlaybackStatus]);

  const handleRemoveFromQueue = useCallback(async (songId) => {
    try {
      await api.removeFromQueue(songId);
      setQueue((prev) => prev.filter((item) => item.song_id !== songId));
    } catch (e) {
      addToast("Failed to remove from queue", "error");
    }
  }, [addToast, setQueue]);

  return {
    // State
    queue, queueRebuilding, whyReason,
    // Actions
    handlePromoteSong, handleRemoveFromQueue,
    // Setters (for WebSocket/poll handlers)
    setQueue, setQueueRebuilding, setWhyReason,
  };
}
