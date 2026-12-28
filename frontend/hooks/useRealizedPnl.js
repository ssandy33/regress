import { useCallback, useEffect, useRef, useState } from 'react';
import { getRealizedPnl } from '../api/client';

/**
 * useRealizedPnl — realized gains and losses for one tax year.
 *
 * Returns `{ data, loading, error, refetch }` like `useDashboard`. An answer for a
 * year that is no longer selected is ignored.
 */
export function useRealizedPnl(year) {
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);
  const latest = useRef(0);

  const refetch = useCallback(async () => {
    const request = ++latest.current;
    setData(null);
    setLoading(true);
    setError(null);
    try {
      const payload = await getRealizedPnl(year);
      if (request === latest.current) setData(payload);
    } catch {
      if (request === latest.current) setError('Failed to load realized P&L');
    } finally {
      if (request === latest.current) setLoading(false);
    }
  }, [year]);

  useEffect(() => {
    refetch();
  }, [refetch]);

  return { data, loading, error, refetch };
}
