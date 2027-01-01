import { useState, useEffect, useRef } from 'react';
import Link from 'next/link';
import { useSearchParams } from 'next/navigation';
import toast from 'react-hot-toast';
import {
  getSettings, updateSetting, getCacheStats, clearCache, checkFredHealth,
  checkSchwabHealth, checkSourceHealth, getBackups, restoreBackup, getCacheFreshness,
  refreshAllCache, refreshStaleCache, getSchwabAuthUrl, exchangeSchwabCallback,
} from '../../api/client';
import DangerZone from './DangerZone';
import ReconcileJournal from './ReconcileJournal';
import TradingRulesSection from './TradingRulesSection';
import TradingObjectivesSection from './TradingObjectivesSection';
import { useJournal } from '../../hooks/useJournal';

function freshnessColor(freshness) {
  if (freshness === 'fresh') return 'text-green-700 dark:text-green-300 bg-green-50 dark:bg-green-900/30';
  if (freshness === 'stale') return 'text-orange-700 dark:text-orange-300 bg-orange-50 dark:bg-orange-900/30';
  return 'text-red-700 dark:text-red-300 bg-red-50 dark:bg-red-900/30';
}

function statusDot(available) {
  return available
    ? 'bg-green-400'
    : 'bg-red-400';
}

// `useStored` marks the one-click reconnect, which never sends a key or secret.
const EMPTY_SCHWAB_SETUP = {
  step: 0, useStored: false, appKey: '', appSecret: '', authUrl: '', callbackUrl: '', saving: false,
};

export default function SettingsPage() {
  // Pull `clearAllData` out of the journal hook so the Danger Zone wipe goes
  // through the same plumbing (toasts, fetchPositions refresh, selection
  // reset) as `removePosition` instead of calling `api/client` directly.
  // ``positions`` is also used as the gate for the Reconcile journal section
  // (issue #139) so it disables both buttons on an empty journal.
  const { clearAllData, reconcilePreview, reconcileApply, positions } = useJournal();
  // Page-scoped tab state (issue #158, Option B). "General" holds the existing
  // infrastructure/data settings; "Trading Rules" holds the rules_config edit
  // surface; "Trading Objectives" holds the target-yield objective (issue #207,
  // shipped V1.0.3). Target yield is an OKR/objective, not a Trading Rule
  // (ADR-001 / Discussion #210) — hence a separate tab.
  //
  // Lazy-initialized from the `?tab=` query param (issue #235) so a deep link
  // such as /settings?tab=rules or /settings?tab=objectives — e.g. a
  // recovery-page "Adjust cap →" / "Set target yield →" CTA — lands directly
  // on the matching tab. Query params are the established codebase pattern
  // (useOptionScanner, JournalPage); URL hashes are used nowhere. Lazy init
  // runs once on mount; later in-page tab clicks are not re-overridden.
  const searchParams = useSearchParams();
  const [activeTab, setActiveTab] = useState(() => {
    const t = searchParams?.get('tab');
    if (t === 'rules') return 'rules';
    if (t === 'objectives') return 'objectives';
    return 'general';
  });
  const [settings, setSettings] = useState(null);
  const [cacheStats, setCacheStats] = useState(null);
  const [fredKey, setFredKey] = useState('');
  const [fredStatus, setFredStatus] = useState(null);
  const [loading, setLoading] = useState(true);
  const [sourceHealth, setSourceHealth] = useState(null);
  const [backups, setBackups] = useState([]);
  const [freshness, setFreshness] = useState([]);
  const [refreshing, setRefreshing] = useState(false);
  const [restoring, setRestoring] = useState(null);
  const [schwabStatus, setSchwabStatus] = useState(null);
  const [schwabTesting, setSchwabTesting] = useState(false);
  const [schwabReconnecting, setSchwabReconnecting] = useState(false);
  const [schwabSetup, setSchwabSetup] = useState(EMPTY_SCHWAB_SETUP);

  useEffect(() => {
    Promise.all([
      getSettings(),
      getCacheStats(),
      checkFredHealth(),
      checkSourceHealth().catch(() => null),
      getBackups().catch(() => []),
      getCacheFreshness().catch(() => []),
    ])
      .then(([s, c, f, h, b, fr]) => {
        setSettings(s);
        setCacheStats(c);
        setFredStatus(f);
        setSourceHealth(h);
        setBackups(b || []);
        setFreshness(fr || []);
      })
      .catch(() => toast.error('Failed to load settings'))
      .finally(() => setLoading(false));
  }, []);

  // "Reconnect Schwab" affordances elsewhere land here: the Trading Rules one
  // sets the ref, the dashboard ones link to /settings#schwab.
  const schwabSectionRef = useRef(null);
  const scrollToSchwabRef = useRef(false);

  useEffect(() => {
    if (window.location.hash === '#schwab') scrollToSchwabRef.current = true;
  }, []);

  useEffect(() => {
    if (activeTab !== 'general' || loading || !scrollToSchwabRef.current) return;
    scrollToSchwabRef.current = false;
    schwabSectionRef.current?.scrollIntoView({ block: 'center' });
  }, [activeTab, loading]);

  const handleReconnectSchwab = async () => {
    setSchwabReconnecting(true);
    try {
      const result = await getSchwabAuthUrl();
      setSchwabSetup({ ...EMPTY_SCHWAB_SETUP, step: 2, useStored: true, authUrl: result.auth_url });
      // May be popup-blocked; the "Open Schwab login" link is the fallback.
      window.open(result.auth_url, '_blank', 'noopener,noreferrer');
    } catch (err) {
      toast.error(err?.response?.data?.detail || 'Failed to generate authorization URL');
      // 422 = nothing usable is stored, so ask for the credentials instead.
      if (err?.response?.status === 422) setSchwabSetup({ ...EMPTY_SCHWAB_SETUP, step: 1 });
    } finally {
      setSchwabReconnecting(false);
    }
  };

  const handleSaveFredKey = async () => {
    if (!fredKey.trim()) return;
    try {
      await updateSetting('fred_api_key', fredKey.trim());
      toast.success('FRED API key saved');
      setFredKey('');
      const f = await checkFredHealth();
      setFredStatus(f);
      const s = await getSettings();
      setSettings(s);
    } catch {
      toast.error('Failed to save API key');
    }
  };

  const handleClearCache = async () => {
    try {
      await clearCache();
      toast.success('Cache cleared');
      const [c, fr] = await Promise.all([getCacheStats(), getCacheFreshness().catch(() => [])]);
      setCacheStats(c);
      setFreshness(fr || []);
    } catch {
      toast.error('Failed to clear cache');
    }
  };

  const handleRefreshAll = async () => {
    setRefreshing(true);
    try {
      const results = await refreshAllCache();
      const ok = results.filter(r => r.status === 'refreshed').length;
      const fail = results.filter(r => r.status === 'failed').length;
      toast.success(`Refreshed ${ok} assets${fail ? `, ${fail} failed` : ''}`);
      const [c, fr] = await Promise.all([getCacheStats(), getCacheFreshness().catch(() => [])]);
      setCacheStats(c);
      setFreshness(fr || []);
    } catch {
      toast.error('Failed to refresh cache');
    } finally {
      setRefreshing(false);
    }
  };

  const handleRefreshStale = async () => {
    setRefreshing(true);
    try {
      const results = await refreshStaleCache();
      if (results.length === 0) {
        toast.success('All data is fresh, nothing to refresh');
      } else {
        const ok = results.filter(r => r.status === 'refreshed').length;
        toast.success(`Refreshed ${ok} stale assets`);
      }
      const [c, fr] = await Promise.all([getCacheStats(), getCacheFreshness().catch(() => [])]);
      setCacheStats(c);
      setFreshness(fr || []);
    } catch {
      toast.error('Failed to refresh stale cache');
    } finally {
      setRefreshing(false);
    }
  };

  const handleRestore = async (filename) => {
    if (!confirm(`Restore database from ${filename}? This will replace the current database.`)) return;
    setRestoring(filename);
    try {
      await restoreBackup(filename);
      toast.success(`Restored from ${filename}`);
      const [c, fr] = await Promise.all([getCacheStats(), getCacheFreshness().catch(() => [])]);
      setCacheStats(c);
      setFreshness(fr || []);
    } catch {
      toast.error('Failed to restore backup');
    } finally {
      setRestoring(null);
    }
  };

  const handleUpdateSetting = async (key, value) => {
    try {
      await updateSetting(key, String(value));
      toast.success('Setting updated');
      const s = await getSettings();
      setSettings(s);
    } catch {
      toast.error('Failed to update setting');
    }
  };

  const cacheSizeKB = cacheStats ? (cacheStats.total_size_bytes / 1024).toFixed(1) : 0;

  const tabClass = (tab) =>
    `px-4 py-2 text-sm font-medium rounded-lg ${
      activeTab === tab
        ? 'bg-blue-600 text-white'
        : 'text-slate-600 dark:text-slate-400 hover:bg-slate-100 dark:hover:bg-slate-800'
    }`;

  return (
    <div className="min-h-screen bg-white dark:bg-slate-900">
      <div className="max-w-2xl mx-auto px-6 py-8">
        {/* Header */}
        <div className="flex items-center justify-between mb-6">
          <h1 className="text-2xl font-bold text-slate-900 dark:text-white">Settings</h1>
          <Link
            href="/"
            className="text-sm text-blue-600 hover:text-blue-700 dark:text-blue-400"
          >
            Back to Analysis
          </Link>
        </div>

        {/* Page-scoped tab bar (issue #158). "Trading Objectives" joined in
            V1.0.3 (issue #207). */}
        <div
          role="tablist"
          aria-label="Settings sections"
          className="flex gap-2 mb-8 border-b border-slate-200 dark:border-slate-700 pb-4"
        >
          <button
            type="button"
            role="tab"
            data-testid="settings-tab-general"
            aria-selected={activeTab === 'general'}
            onClick={() => setActiveTab('general')}
            className={tabClass('general')}
          >
            General
          </button>
          <button
            type="button"
            role="tab"
            data-testid="settings-rules-tab"
            aria-selected={activeTab === 'rules'}
            onClick={() => setActiveTab('rules')}
            className={tabClass('rules')}
          >
            Trading Rules
          </button>
          <button
            type="button"
            role="tab"
            data-testid="settings-objectives-tab"
            aria-selected={activeTab === 'objectives'}
            onClick={() => setActiveTab('objectives')}
            className={tabClass('objectives')}
          >
            Trading Objectives
          </button>
        </div>

        {activeTab === 'objectives' ? (
          <div role="tabpanel" aria-label="Trading Objectives">
            <TradingObjectivesSection />
          </div>
        ) : activeTab === 'rules' ? (
          <div role="tabpanel" aria-label="Trading Rules">
            {/* `onSwitchToTab` lets the sizing-cap "Reconnect Schwab" affordance
                (#234 §6) jump to the General tab without using a hash anchor —
                settings nav is query-param based, not hash-based. */}
            <TradingRulesSection onSwitchToTab={(tab) => {
              scrollToSchwabRef.current = tab === 'general';
              setActiveTab(tab);
            }} />
          </div>
        ) : loading ? (
          <div className="flex items-center justify-center py-24">
            <svg className="w-8 h-8 animate-spin text-blue-600" viewBox="0 0 24 24" fill="none">
              <circle className="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" strokeWidth="4" />
              <path className="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4z" />
            </svg>
          </div>
        ) : (
        <div role="tabpanel" aria-label="General" className="space-y-8">
          {/* Data Source Status */}
          <section className="bg-slate-50 dark:bg-slate-800 rounded-xl p-6 border border-slate-200 dark:border-slate-700">
            <h2 className="text-lg font-semibold text-slate-900 dark:text-white mb-4">Data Source Status</h2>
            <div className="space-y-3">
              {['yfinance', 'fred', 'zillow'].map((source) => {
                const info = sourceHealth?.[source];
                return (
                  <div key={source} className="flex items-center justify-between">
                    <div className="flex items-center gap-2">
                      <span className={`w-2.5 h-2.5 rounded-full ${info ? statusDot(info.available) : 'bg-slate-300'}`} />
                      <span className="text-sm font-medium text-slate-700 dark:text-slate-300 capitalize">
                        {source === 'yfinance' ? 'Yahoo Finance' : source === 'fred' ? 'FRED' : 'Zillow'}
                      </span>
                    </div>
                    <span className="text-xs text-slate-500 dark:text-slate-400">
                      {info ? (info.available ? 'Online' : info.error || 'Unavailable') : 'Unknown'}
                    </span>
                  </div>
                );
              })}
            </div>
          </section>

          {/* FRED API Key */}
          <section className="bg-slate-50 dark:bg-slate-800 rounded-xl p-6 border border-slate-200 dark:border-slate-700">
            <h2 className="text-lg font-semibold text-slate-900 dark:text-white mb-1">FRED API Key</h2>
            <p className="text-sm text-slate-500 dark:text-slate-400 mb-4">
              Required for interest rate and housing data from the Federal Reserve.
            </p>

            <div className="flex items-center gap-2 mb-3">
              <span className={`w-2 h-2 rounded-full ${
                fredStatus?.valid ? 'bg-green-400' : fredStatus?.configured ? 'bg-yellow-400' : 'bg-red-400'
              }`} />
              <span className="text-sm text-slate-700 dark:text-slate-300">
                {fredStatus?.valid ? 'Connected and working' : fredStatus?.configured ? 'Key set but validation failed' : 'Not configured'}
              </span>
            </div>

            <div className="flex gap-2">
              <input
                id="fred-api-key"
                name="fred-api-key"
                type="password"
                value={fredKey}
                onChange={(e) => setFredKey(e.target.value)}
                placeholder={settings?.fred_api_key_set ? 'Key is set (enter new to replace)' : 'Enter your FRED API key'}
                className="flex-1 px-3 py-2 text-sm border border-slate-300 dark:border-slate-600 rounded-lg bg-white dark:bg-slate-700 text-slate-900 dark:text-slate-100 outline-none focus:ring-2 focus:ring-blue-500"
              />
              <button
                onClick={handleSaveFredKey}
                disabled={!fredKey.trim()}
                className="px-4 py-2 text-sm bg-blue-600 text-white rounded-lg hover:bg-blue-700 disabled:bg-blue-400"
              >
                Save
              </button>
            </div>

            {!fredStatus?.configured && (
              <p className="text-xs text-slate-400 mt-2">
                Get a free key at{' '}
                <a href="https://fred.stlouisfed.org/docs/api/api_key.html" target="_blank" rel="noopener noreferrer" className="text-blue-500 underline">
                  fred.stlouisfed.org
                </a>
              </p>
            )}
          </section>

          {/* Schwab API */}
          <section id="schwab" ref={schwabSectionRef} className="bg-slate-50 dark:bg-slate-800 rounded-xl p-6 border border-slate-200 dark:border-slate-700">
            <h2 className="text-lg font-semibold text-slate-900 dark:text-white mb-1">Schwab API</h2>
            <p className="text-sm text-slate-500 dark:text-slate-400 mb-4">
              OAuth 2.0 connection for Schwab market data and trade import.
            </p>

            <div className="flex items-center gap-2 mb-3">
              <span className={`w-2 h-2 rounded-full ${
                settings?.schwab_configured ? 'bg-green-400' : 'bg-red-400'
              }`} />
              <span className="text-sm text-slate-700 dark:text-slate-300">
                {settings?.schwab_configured ? 'Configured' : 'Not configured'}
              </span>
            </div>

            {settings?.schwab_configured ? (
              <div className="space-y-3">
                {settings.schwab_token_expires && (
                  <p className="text-xs text-slate-500 dark:text-slate-400">
                    Refresh token expires: {new Date(settings.schwab_token_expires).toLocaleString()}
                  </p>
                )}
                <div className="flex flex-wrap gap-2">
                  <button
                    onClick={handleReconnectSchwab}
                    disabled={schwabReconnecting || schwabSetup.saving}
                    className="px-4 py-2 text-sm bg-blue-600 text-white rounded-lg hover:bg-blue-700 disabled:bg-blue-400"
                  >
                    Reconnect Schwab
                  </button>
                  <button
                    onClick={async () => {
                      setSchwabTesting(true);
                      try {
                        const result = await checkSchwabHealth();
                        setSchwabStatus(result);
                        if (result.valid) {
                          toast.success('Schwab connection is working');
                        } else {
                          toast.error(result.error || 'Schwab connection test failed');
                        }
                      } catch {
                        toast.error('Failed to test Schwab connection');
                      } finally {
                        setSchwabTesting(false);
                      }
                    }}
                    disabled={schwabTesting}
                    className="px-4 py-2 text-sm border border-slate-300 dark:border-slate-600 text-slate-700 dark:text-slate-300 rounded-lg hover:bg-slate-100 dark:hover:bg-slate-600 disabled:opacity-50"
                  >
                    {schwabTesting ? 'Testing...' : 'Test Connection'}
                  </button>
                </div>
                <button
                  type="button"
                  aria-expanded={schwabSetup.step === 1}
                  onClick={() => setSchwabSetup({ ...EMPTY_SCHWAB_SETUP, step: schwabSetup.step === 1 ? 0 : 1 })}
                  disabled={schwabReconnecting || schwabSetup.saving}
                  className="text-sm text-blue-600 hover:text-blue-700 dark:text-blue-400 disabled:opacity-50"
                >
                  Use a different App Key / Secret
                </button>
                {schwabStatus && (
                  <div className="flex items-center gap-2 mt-2">
                    <span className={`w-2 h-2 rounded-full ${schwabStatus.valid ? 'bg-green-400' : 'bg-red-400'}`} />
                    <span className="text-xs text-slate-500 dark:text-slate-400">
                      {schwabStatus.valid ? 'Connection verified' : schwabStatus.error || 'Verification failed'}
                    </span>
                  </div>
                )}
              </div>
            ) : null}

            {/* Setup flow — shown when not configured or reconnecting */}
            {(schwabSetup.step > 0 || !settings?.schwab_configured) && (
              <div className="mt-4 bg-white dark:bg-slate-700 rounded-lg border border-slate-200 dark:border-slate-600 p-4 space-y-4">
                {/* Step 1: Enter credentials */}
                {(schwabSetup.step === 0 || schwabSetup.step === 1) && (
                  <div className="space-y-3">
                    <p className="text-sm font-medium text-slate-700 dark:text-slate-300">Step 1: Enter your Schwab Developer App credentials</p>
                    <input
                      type="text"
                      placeholder="App Key (Client ID)"
                      value={schwabSetup.appKey}
                      onChange={(e) => setSchwabSetup(s => ({ ...s, appKey: e.target.value }))}
                      className="w-full px-3 py-2 text-sm border border-slate-300 dark:border-slate-600 rounded-lg bg-white dark:bg-slate-800 text-slate-900 dark:text-slate-100"
                    />
                    <input
                      type="password"
                      placeholder="App Secret (Client Secret)"
                      value={schwabSetup.appSecret}
                      onChange={(e) => setSchwabSetup(s => ({ ...s, appSecret: e.target.value }))}
                      className="w-full px-3 py-2 text-sm border border-slate-300 dark:border-slate-600 rounded-lg bg-white dark:bg-slate-800 text-slate-900 dark:text-slate-100"
                    />
                    <div className="flex gap-2">
                      <button
                        onClick={async () => {
                          if (!schwabSetup.appKey.trim() || !schwabSetup.appSecret.trim()) {
                            toast.error('Both App Key and App Secret are required');
                            return;
                          }
                          try {
                            const result = await getSchwabAuthUrl(schwabSetup.appKey.trim());
                            setSchwabSetup(s => ({ ...s, step: 2, authUrl: result.auth_url }));
                          } catch {
                            toast.error('Failed to generate authorization URL');
                          }
                        }}
                        disabled={!schwabSetup.appKey.trim() || !schwabSetup.appSecret.trim()}
                        className="px-4 py-2 text-sm bg-blue-600 text-white rounded-lg hover:bg-blue-700 disabled:bg-blue-400"
                      >
                        Next
                      </button>
                      {settings?.schwab_configured && (
                        <button
                          onClick={() => setSchwabSetup(EMPTY_SCHWAB_SETUP)}
                          className="px-4 py-2 text-sm text-slate-600 dark:text-slate-400 hover:text-slate-800 dark:hover:text-slate-200"
                        >
                          Cancel
                        </button>
                      )}
                    </div>
                    <p className="text-xs text-slate-400">
                      Need credentials? Create an app at{' '}
                      <a href="https://developer.schwab.com" target="_blank" rel="noopener noreferrer" className="text-blue-500 underline">
                        developer.schwab.com
                      </a>
                      {' '}with callback URL: <code className="text-xs bg-slate-100 dark:bg-slate-800 px-1 rounded">https://127.0.0.1:8089/callback</code>
                    </p>
                  </div>
                )}

                {/* Step 2: Authorize and paste callback */}
                {schwabSetup.step === 2 && (
                  <div className="space-y-3">
                    <p className="text-sm font-medium text-slate-700 dark:text-slate-300">{schwabSetup.useStored ? 'Step 1' : 'Step 2'}: Authorize with Schwab</p>
                    <ol className="text-sm text-slate-600 dark:text-slate-400 list-decimal list-inside space-y-1">
                      <li>Click the link below to open Schwab&apos;s login page</li>
                      <li>Log in and authorize the application</li>
                      <li>You&apos;ll be redirected to a page that won&apos;t load — that&apos;s expected</li>
                      <li>Copy the <strong>full URL</strong> from your browser&apos;s address bar</li>
                    </ol>
                    <a
                      href={schwabSetup.authUrl}
                      target="_blank"
                      rel="noopener noreferrer"
                      className="inline-block px-4 py-2 text-sm bg-blue-600 text-white rounded-lg hover:bg-blue-700"
                    >
                      Open Schwab login
                    </a>

                    <p className="text-sm font-medium text-slate-700 dark:text-slate-300 pt-2">{schwabSetup.useStored ? 'Step 2' : 'Step 3'}: Paste the callback URL</p>
                    <input
                      type="text"
                      placeholder="https://127.0.0.1:8089/callback?code=..."
                      value={schwabSetup.callbackUrl}
                      onChange={(e) => setSchwabSetup(s => ({ ...s, callbackUrl: e.target.value }))}
                      className="w-full px-3 py-2 text-sm border border-slate-300 dark:border-slate-600 rounded-lg bg-white dark:bg-slate-800 text-slate-900 dark:text-slate-100"
                    />
                    <div className="flex gap-2">
                      <button
                        onClick={async () => {
                          if (!schwabSetup.callbackUrl.trim()) {
                            toast.error('Please paste the callback URL');
                            return;
                          }
                          setSchwabSetup(s => ({ ...s, saving: true }));
                          try {
                            await exchangeSchwabCallback(
                              schwabSetup.callbackUrl.trim(),
                              schwabSetup.useStored
                                ? {}
                                : { appKey: schwabSetup.appKey.trim(), appSecret: schwabSetup.appSecret.trim() },
                            );
                            toast.success('Schwab connected successfully!');
                            setSchwabSetup(EMPTY_SCHWAB_SETUP);
                            const s = await getSettings();
                            setSettings(s);
                          } catch (err) {
                            const detail = err?.response?.data?.detail;
                            toast.error(detail || 'Failed to exchange authorization code');
                            // A typed secret is cleared, so go back and ask for it again:
                            // retrying blank would pair the typed key with the stored secret.
                            setSchwabSetup(s => (
                              s.useStored ? s : { ...s, step: 1, appSecret: '', callbackUrl: '' }
                            ));
                            return;
                          } finally {
                            setSchwabSetup(s => ({ ...s, saving: false }));
                          }
                        }}
                        disabled={!schwabSetup.callbackUrl.trim() || schwabSetup.saving}
                        className="px-4 py-2 text-sm bg-blue-600 text-white rounded-lg hover:bg-blue-700 disabled:bg-blue-400"
                      >
                        {schwabSetup.saving ? 'Connecting...' : 'Connect'}
                      </button>
                      <button
                        onClick={() => setSchwabSetup(s => (s.useStored ? EMPTY_SCHWAB_SETUP : { ...s, step: 1 }))}
                        className="px-4 py-2 text-sm text-slate-600 dark:text-slate-400 hover:text-slate-800 dark:hover:text-slate-200"
                      >
                        {schwabSetup.useStored ? 'Cancel' : 'Back'}
                      </button>
                    </div>
                  </div>
                )}
              </div>
            )}
          </section>

          {/* Data Freshness Dashboard */}
          <section className="bg-slate-50 dark:bg-slate-800 rounded-xl p-6 border border-slate-200 dark:border-slate-700">
            <div className="flex items-center justify-between mb-4">
              <div>
                <h2 className="text-lg font-semibold text-slate-900 dark:text-white">Data Freshness</h2>
                <p className="text-sm text-slate-500 dark:text-slate-400">Age and freshness of cached datasets.</p>
              </div>
              <div className="flex gap-2">
                <button
                  onClick={handleRefreshStale}
                  disabled={refreshing}
                  className="px-3 py-1.5 text-xs border border-orange-300 dark:border-orange-700 text-orange-600 dark:text-orange-400 rounded-lg hover:bg-orange-50 dark:hover:bg-orange-900/20 disabled:opacity-50"
                >
                  {refreshing ? 'Refreshing...' : 'Refresh Stale'}
                </button>
                <button
                  onClick={handleRefreshAll}
                  disabled={refreshing}
                  className="px-3 py-1.5 text-xs bg-blue-600 text-white rounded-lg hover:bg-blue-700 disabled:opacity-50"
                >
                  Refresh All
                </button>
              </div>
            </div>

            {freshness.length === 0 ? (
              <p className="text-sm text-slate-400">No cached data.</p>
            ) : (
              <div className="overflow-x-auto">
                <table className="w-full text-sm">
                  <thead>
                    <tr className="border-b border-slate-200 dark:border-slate-700">
                      <th className="text-left px-3 py-2 text-xs font-medium text-slate-500 dark:text-slate-400">Asset</th>
                      <th className="text-left px-3 py-2 text-xs font-medium text-slate-500 dark:text-slate-400">Source</th>
                      <th className="text-right px-3 py-2 text-xs font-medium text-slate-500 dark:text-slate-400">Age</th>
                      <th className="text-right px-3 py-2 text-xs font-medium text-slate-500 dark:text-slate-400">Status</th>
                    </tr>
                  </thead>
                  <tbody>
                    {freshness.map((entry) => (
                      <tr key={entry.asset_key} className={`border-b border-slate-100 dark:border-slate-700/50 ${entry.freshness === 'very_stale' ? 'bg-red-50/50 dark:bg-red-900/10' : entry.freshness === 'stale' ? 'bg-orange-50/50 dark:bg-orange-900/10' : ''}`}>
                        <td className="px-3 py-2 font-medium text-slate-900 dark:text-white truncate max-w-[200px]">{entry.asset_key}</td>
                        <td className="px-3 py-2 text-slate-600 dark:text-slate-400">{entry.source}</td>
                        <td className="px-3 py-2 text-right text-slate-600 dark:text-slate-400">{entry.age_days}d</td>
                        <td className="px-3 py-2 text-right">
                          <span className={`text-xs px-2 py-0.5 rounded-full ${freshnessColor(entry.freshness)}`}>
                            {entry.freshness === 'very_stale' ? 'Very Stale' : entry.freshness === 'stale' ? 'Stale' : 'Fresh'}
                          </span>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </section>

          {/* Cache Management */}
          <section className="bg-slate-50 dark:bg-slate-800 rounded-xl p-6 border border-slate-200 dark:border-slate-700">
            <h2 className="text-lg font-semibold text-slate-900 dark:text-white mb-1">Cache</h2>
            <p className="text-sm text-slate-500 dark:text-slate-400 mb-4">
              Cached data reduces API calls and speeds up analysis.
            </p>

            <div className="grid grid-cols-2 gap-4 mb-4">
              <div>
                <div className="text-2xl font-bold text-slate-900 dark:text-white">{cacheStats?.entry_count || 0}</div>
                <div className="text-xs text-slate-500">Cached datasets</div>
              </div>
              <div>
                <div className="text-2xl font-bold text-slate-900 dark:text-white">{cacheSizeKB} KB</div>
                <div className="text-xs text-slate-500">Total size</div>
              </div>
            </div>

            <button
              onClick={handleClearCache}
              className="px-4 py-2 text-sm border border-red-300 dark:border-red-700 text-red-600 dark:text-red-400 rounded-lg hover:bg-red-50 dark:hover:bg-red-900/20"
            >
              Clear All Cache
            </button>
          </section>

          {/* Database Backups */}
          <section className="bg-slate-50 dark:bg-slate-800 rounded-xl p-6 border border-slate-200 dark:border-slate-700">
            <h2 className="text-lg font-semibold text-slate-900 dark:text-white mb-1">Database Backups</h2>
            <p className="text-sm text-slate-500 dark:text-slate-400 mb-4">
              Automatic backups are created on each server start. Restore to a previous state if needed.
            </p>

            {backups.length === 0 ? (
              <p className="text-sm text-slate-400">No backups available.</p>
            ) : (
              <div className="space-y-2">
                {backups.map((b) => (
                  <div key={b.filename} className="flex items-center justify-between px-3 py-2 bg-white dark:bg-slate-700 rounded-lg border border-slate-200 dark:border-slate-600">
                    <div>
                      <div className="text-sm font-medium text-slate-900 dark:text-white">{b.filename}</div>
                      <div className="text-xs text-slate-500 dark:text-slate-400">
                        {new Date(b.created_at).toLocaleString()} &middot; {(b.size_bytes / 1024).toFixed(1)} KB
                      </div>
                    </div>
                    <button
                      onClick={() => handleRestore(b.filename)}
                      disabled={restoring === b.filename}
                      className="px-3 py-1 text-xs border border-slate-300 dark:border-slate-600 text-slate-700 dark:text-slate-300 rounded-lg hover:bg-slate-100 dark:hover:bg-slate-600 disabled:opacity-50"
                    >
                      {restoring === b.filename ? 'Restoring...' : 'Restore'}
                    </button>
                  </div>
                ))}
              </div>
            )}
          </section>

          {/* Preferences */}
          <section className="bg-slate-50 dark:bg-slate-800 rounded-xl p-6 border border-slate-200 dark:border-slate-700">
            <h2 className="text-lg font-semibold text-slate-900 dark:text-white mb-4">Preferences</h2>

            <div className="space-y-4">
              <div>
                <label htmlFor="default-date-range" className="block text-sm text-slate-700 dark:text-slate-300 mb-1">Default Date Range</label>
                <select
                  id="default-date-range"
                  name="default-date-range"
                  value={settings?.default_date_range_years || 5}
                  onChange={(e) => handleUpdateSetting('default_date_range_years', e.target.value)}
                  className="w-full px-3 py-2 text-sm border border-slate-300 dark:border-slate-600 rounded-lg bg-white dark:bg-slate-700 text-slate-900 dark:text-slate-100"
                >
                  <option value="1">1 Year</option>
                  <option value="3">3 Years</option>
                  <option value="5">5 Years</option>
                  <option value="10">10 Years</option>
                </select>
              </div>
            </div>
          </section>

          {/* Reconcile journal — non-destructive escape hatch that re-derives
              every position's lifecycle state from the trade ledger (#139). */}
          <ReconcileJournal
            previewReconcile={reconcilePreview}
            applyReconcile={reconcileApply}
            positionCount={positions.length}
          />

          {/* Danger Zone — destructive cross-cutting actions (clear all journal data) */}
          <DangerZone onClear={clearAllData} />
        </div>
        )}
      </div>
    </div>
  );
}
