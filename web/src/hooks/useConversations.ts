'use client';

// Conversations drawer list + infinite-scroll pager. Ported from
// client/app.js's convoPager/refreshConversations/loadMoreConversations.

import { useCallback, useRef, useState } from 'react';
import { apiRetry, isAuthError, isRetryableApiError } from '@/lib/api';
import { CONVO_PAGE_SIZE, mergeConvoPage } from '@/lib/convo';
import type { ApiError, Conversation, ConversationsResponse } from '@/lib/types';

export interface UseConversationsHandle {
  conversations: Conversation[];
  loading: boolean;
  loadingMore: boolean;
  hasMore: boolean;
  error: string | null;
  refresh: (selectId?: string | number | null) => Promise<void>;
  loadMore: () => Promise<void>;
}

export function useConversations(onAuthError: (message: string) => void): UseConversationsHandle {
  const [conversations, setConversations] = useState<Conversation[]>([]);
  const [loading, setLoading] = useState(false);
  const [loadingMore, setLoadingMore] = useState(false);
  const [hasMore, setHasMore] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const epochRef = useRef(0);
  const offsetRef = useRef(0);
  const seenIdsRef = useRef<Set<string | number>>(new Set());
  const loadingRef = useRef(false);
  const hasMoreRef = useRef(true);

  const refresh = useCallback(async (_selectId?: string | number | null) => {
    epochRef.current += 1;
    const epoch = epochRef.current;
    offsetRef.current = 0;
    seenIdsRef.current = new Set();
    hasMoreRef.current = true;
    loadingRef.current = false;
    setHasMore(true);
    setError(null);

    const hadContent = conversations.length > 0;
    if (!hadContent) setLoading(true);

    try {
      const data = await apiRetry<ConversationsResponse>(`/conversations?limit=${CONVO_PAGE_SIZE}&offset=0`);
      if (epoch !== epochRef.current) return;
      const rows = data.conversations || [];
      offsetRef.current = rows.length;
      const nextHasMore = typeof data.has_more === 'boolean' ? data.has_more : rows.length >= CONVO_PAGE_SIZE;
      hasMoreRef.current = nextHasMore;
      setHasMore(nextHasMore);
      rows.forEach((r) => seenIdsRef.current.add(r.id));
      setConversations(rows);
    } catch (err) {
      if (epoch !== epochRef.current) return;
      if (isAuthError(err)) {
        onAuthError((err as ApiError).message || 'Invalid or expired API token.');
        return;
      }
      if (hadContent) {
        setError(`Couldn't refresh: ${(err as Error).message}`);
      } else {
        setError((err as Error).message || 'Failed to load conversations.');
      }
    } finally {
      if (epoch === epochRef.current) setLoading(false);
    }
  }, [conversations.length, onAuthError]);

  const loadMore = useCallback(async () => {
    if (loadingRef.current || !hasMoreRef.current) return;
    const epoch = epochRef.current;
    loadingRef.current = true;
    setLoadingMore(true);
    try {
      const data = await apiRetry<ConversationsResponse>(
        `/conversations?limit=${CONVO_PAGE_SIZE}&offset=${offsetRef.current}`,
      );
      if (epoch !== epochRef.current) return;
      const rows = data.conversations || [];
      const merged = mergeConvoPage({
        existingIds: seenIdsRef.current,
        rows,
        hasMoreFromServer: typeof data.has_more === 'boolean' ? data.has_more : null,
      });
      offsetRef.current += rows.length;
      seenIdsRef.current = merged.seenIds;
      hasMoreRef.current = merged.hasMore;
      setHasMore(merged.hasMore);
      if (merged.fresh.length) {
        setConversations((prev) => [...prev, ...(merged.fresh as Conversation[])]);
      }
    } catch (err) {
      if (epoch !== epochRef.current) return;
      if (isAuthError(err)) {
        hasMoreRef.current = false;
        setHasMore(false);
        onAuthError((err as ApiError).message || 'Invalid or expired API token.');
        return;
      }
      if (!isRetryableApiError(err)) {
        hasMoreRef.current = false;
        setHasMore(false);
      }
    } finally {
      if (epoch === epochRef.current) {
        loadingRef.current = false;
        setLoadingMore(false);
      }
    }
  }, [onAuthError]);

  return { conversations, loading, loadingMore, hasMore, error, refresh, loadMore };
}
