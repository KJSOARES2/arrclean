import React, { useState } from 'react';
import {
  Layers,
  Search,
  ArrowRightLeft,
  Check,
  EyeOff,
  Trash2,
  CheckCheck,
  Film,
  Tv,
  HardDrive,
  Link,
  ChevronLeft,
  ChevronRight,
  ShieldAlert,
  Play,
} from 'lucide-react';
import { Header } from '../components/Header';
import { StatusBadge } from '../components/StatusBadge';
import { QualityBadge } from '../components/QualityBadge';
import { LoadingSpinner } from '../components/LoadingSpinner';
import { EmptyState } from '../components/EmptyState';
import { ConfirmDialog } from '../components/ConfirmDialog';
import { usePolling } from '../hooks/usePolling';
import { api } from '../api/client';
import { formatBytes } from '../utils/formatters';
import type { DuplicatePair } from '../api/types';

export const Duplicates: React.FC = () => {
  const [page, setPage] = useState(1);
  const [statusFilter, setStatusFilter] = useState<string>('PENDING_REVIEW');
  const [mediaTypeFilter, setMediaTypeFilter] = useState<string>('');
  const [searchQuery, setSearchQuery] = useState<string>('');
  const [selectedIds, setSelectedIds] = useState<number[]>([]);

  const [confirmDialog, setConfirmDialog] = useState<{
    isOpen: boolean;
    title: string;
    message: string;
    isDestructive?: boolean;
    onConfirm: () => void;
  }>({
    isOpen: false,
    title: '',
    message: '',
    onConfirm: () => {},
  });

  const { data, loading, refresh } = usePolling(
    () =>
      api.listDuplicates({
        page,
        limit: 15,
        status: statusFilter || undefined,
        media_type: mediaTypeFilter || undefined,
        search: searchQuery || undefined,
      }),
    10000
  );

  const toggleSelect = (id: number) => {
    setSelectedIds((prev) =>
      prev.includes(id) ? prev.filter((item) => item !== id) : [...prev, id]
    );
  };

  const toggleSelectAll = () => {
    if (!data?.items) return;
    const visibleIds = data.items.map((i) => i.id);
    const allSelected = visibleIds.every((id) => selectedIds.includes(id));
    if (allSelected) {
      setSelectedIds((prev) => prev.filter((id) => !visibleIds.includes(id)));
    } else {
      setSelectedIds((prev) => Array.from(new Set([...prev, ...visibleIds])));
    }
  };

  const handleBatchApprove = async () => {
    if (selectedIds.length === 0) return;
    try {
      const res = await api.batchApproveDuplicates(selectedIds);
      setSelectedIds([]);
      alert(res.message || `Approved ${selectedIds.length} duplicates.`);
      refresh();
    } catch (e) {
      alert(`Error during batch approval: ${e}`);
    }
  };

  const handleBatchIgnore = async () => {
    if (selectedIds.length === 0) return;
    try {
      const res = await api.batchIgnoreDuplicates(selectedIds);
      setSelectedIds([]);
      alert(res.message || `Ignored ${selectedIds.length} duplicates.`);
      refresh();
    } catch (e) {
      alert(`Error during batch ignore: ${e}`);
    }
  };

  const handleApprove = async (id: number) => {
    try {
      await api.approveDuplicate(id);
      refresh();
    } catch (e) {
      alert(`Error approving duplicate: ${e}`);
    }
  };

  const handleSwap = async (id: number) => {
    try {
      await api.swapDuplicate(id);
      refresh();
    } catch (e) {
      alert(`Error swapping duplicate: ${e}`);
    }
  };

  const handleIgnore = async (id: number) => {
    try {
      await api.ignoreDuplicate(id);
      refresh();
    } catch (e) {
      alert(`Error ignoring duplicate: ${e}`);
    }
  };

  const handleForceDelete = (pair: DuplicatePair) => {
    setConfirmDialog({
      isOpen: true,
      title: 'Force Delete Duplicate Immediately?',
      message: `Are you sure you want to permanently delete the inferior copy for "${pair.title}"? This bypasses qBittorrent seeding retention requirements and dry-run protection.`,
      isDestructive: true,
      onConfirm: async () => {
        try {
          await api.forceDeleteDuplicate(pair.id);
          setConfirmDialog((prev) => ({ ...prev, isOpen: false }));
          refresh();
        } catch (e) {
          alert(`Error during forced deletion: ${e}`);
        }
      },
    });
  };

  const handleApproveAll = () => {
    setConfirmDialog({
      isOpen: true,
      title: 'Approve All Pending Duplicates?',
      message:
        'All pending duplicate pairs will have their winners retained. Inferior copies will either be deleted or transferred to the Seed-Lock queue if active in qBittorrent.',
      onConfirm: async () => {
        try {
          const res = await api.approveAllDuplicates();
          setConfirmDialog((prev) => ({ ...prev, isOpen: false }));
          alert(res.message || `Approved ${res.count} duplicates.`);
          refresh();
        } catch (e) {
          alert(`Error during bulk approval: ${e}`);
        }
      },
    });
  };

  const handleExecuteApproved = () => {
    setConfirmDialog({
      isOpen: true,
      title: 'Execute All Approved Cleanups?',
      message:
        'All approved duplicate cleanups will be processed in the background. If live deletion mode is active, inferior files will be unlinked or removed from media storage, and any seeding torrents will be transferred to the Seed-Lock Watchlist.',
      onConfirm: async () => {
        try {
          const res = await api.executeApproved();
          setConfirmDialog((prev) => ({ ...prev, isOpen: false }));
          alert(res.message || 'Cleanup execution initiated in the background.');
          refresh();
        } catch (e) {
          alert(`Error executing approved cleanups: ${e}`);
        }
      },
    });
  };

  return (
    <div className="flex-1 flex flex-col">
      <Header
        title="Duplicates Review Queue"
        subtitle="Evaluate and resolve media duplicates using custom format scores and stream metrics"
        onRefresh={refresh}
      />

      <div className="p-4 sm:p-6 lg:p-8 space-y-5 sm:space-y-6 max-w-7xl w-full mx-auto">
        {/* Filters and Controls */}
        <div className="glass-card p-3.5 sm:p-4 flex flex-col lg:flex-row lg:items-center justify-between gap-3.5 sm:gap-4">
          <div className="flex flex-wrap items-center gap-2.5 sm:gap-3 flex-1">
            {/* Search */}
            <div className="relative w-full sm:w-auto flex-1 min-w-0 sm:min-w-[200px]">
              <Search className="w-4 h-4 absolute left-3 top-3 text-slate-400" />
              <input
                type="text"
                placeholder="Search duplicates by title..."
                value={searchQuery}
                onChange={(e) => {
                  setSearchQuery(e.target.value);
                  setPage(1);
                }}
                className="w-full pl-9 pr-4 py-2 bg-slate-900 border border-slate-800 rounded-xl text-xs text-slate-200 placeholder-slate-500 focus:outline-none focus:border-emerald-500 transition-colors"
              />
            </div>

            {/* Status Filter */}
            <select
              value={statusFilter}
              onChange={(e) => {
                setStatusFilter(e.target.value);
                setPage(1);
              }}
              className="w-full sm:w-auto bg-slate-900 border border-slate-800 text-xs text-slate-300 rounded-xl px-3 py-2 focus:outline-none focus:border-emerald-500"
            >
              <option value="">All Statuses</option>
              <option value="PENDING_REVIEW">Pending Review</option>
              <option value="APPROVED">Approved</option>
              <option value="SEED_LOCKED">Seed-Locked</option>
              <option value="COMPLETED">Completed</option>
              <option value="IGNORED">Ignored</option>
            </select>

            {/* Media Type Filter */}
            <select
              value={mediaTypeFilter}
              onChange={(e) => {
                setMediaTypeFilter(e.target.value);
                setPage(1);
              }}
              className="w-full sm:w-auto bg-slate-900 border border-slate-800 text-xs text-slate-300 rounded-xl px-3 py-2 focus:outline-none focus:border-emerald-500"
            >
              <option value="">All Media Types</option>
              <option value="movie">Movies</option>
              <option value="episode">Episodes</option>
            </select>

            {/* Select All Visible toggle */}
            {data && data.items.length > 0 && (
              <button
                type="button"
                onClick={toggleSelectAll}
                className="text-xs text-slate-400 hover:text-white px-2.5 py-1.5 rounded-lg bg-slate-900 border border-slate-800 transition-colors flex items-center space-x-1.5"
                title="Select or deselect all items currently displayed on this page"
              >
                <input
                  type="checkbox"
                  readOnly
                  checked={
                    data.items.length > 0 &&
                    data.items.every((i) => selectedIds.includes(i.id))
                  }
                  className="rounded bg-slate-800 border-slate-700 text-emerald-500 focus:ring-0 cursor-pointer pointer-events-none w-3.5 h-3.5"
                />
                <span>Select Page</span>
              </button>
            )}
          </div>

          {/* Bulk Action */}
          <div className="flex flex-col sm:flex-row items-stretch sm:items-center gap-2 sm:gap-3 shrink-0">
            <button
              onClick={handleExecuteApproved}
              className="flex items-center justify-center space-x-2 px-3.5 py-2.5 sm:py-2 bg-blue-600 hover:bg-blue-500 text-white rounded-xl text-xs font-semibold shadow-md shadow-blue-950/40 transition-colors min-h-[40px] sm:min-h-0"
              title="Process and execute cleanup on all approved pairs"
            >
              <Play className="w-4 h-4 shrink-0" />
              <span>Execute Approved</span>
            </button>
            <button
              onClick={handleApproveAll}
              className="flex items-center justify-center space-x-2 px-3.5 py-2.5 sm:py-2 bg-emerald-600 hover:bg-emerald-500 text-white rounded-xl text-xs font-semibold shadow-md shadow-emerald-950/40 transition-colors min-h-[40px] sm:min-h-0"
            >
              <CheckCheck className="w-4 h-4 shrink-0" />
              <span>Approve All Pending</span>
            </button>
          </div>
        </div>

        {/* Floating / Sticky Batch Actions Bar */}
        {selectedIds.length > 0 && (
          <div className="glass-card p-3.5 sm:p-4 bg-emerald-950/20 border-emerald-500/30 flex flex-col sm:flex-row items-center justify-between gap-3 animate-fade-in shadow-xl">
            <div className="flex items-center space-x-3 text-xs text-emerald-300 font-medium">
              <span className="font-mono bg-emerald-500/20 px-2 py-0.5 rounded-md border border-emerald-500/30 text-white font-bold">
                {selectedIds.length}
              </span>
              <span>duplicate(s) selected</span>
            </div>
            <div className="flex flex-wrap items-center gap-2">
              <button
                onClick={handleBatchApprove}
                className="px-3 py-1.5 rounded-xl bg-emerald-600 hover:bg-emerald-500 text-white text-xs font-semibold shadow-md shadow-emerald-950/40 transition-colors flex items-center space-x-1.5"
              >
                <Check className="w-3.5 h-3.5" />
                <span>Approve Selected ({selectedIds.length})</span>
              </button>
              <button
                onClick={handleBatchIgnore}
                className="px-3 py-1.5 rounded-xl bg-slate-800 hover:bg-slate-700 text-slate-300 text-xs font-semibold border border-slate-700 transition-colors flex items-center space-x-1.5"
              >
                <EyeOff className="w-3.5 h-3.5" />
                <span>Ignore Selected</span>
              </button>
              <button
                onClick={() => setSelectedIds([])}
                className="text-xs text-slate-400 hover:text-white px-2 py-1 underline transition-colors"
              >
                Clear
              </button>
            </div>
          </div>
        )}

        {/* Content Area */}
        {loading && !data ? (
          <LoadingSpinner message="Scanning duplicate database..." />
        ) : !data || data.items.length === 0 ? (
          <EmptyState
            title="No duplicates found"
            description="Your library is clean! Either no duplicate movies/episodes were found matching these filters, or the initial scan has not yet run."
            actionText="Run Full Scan"
            onAction={() => api.triggerScan().then(refresh)}
          />
        ) : (
          <div className="space-y-5">
            {data.items.map((pair) => (
              <div
                key={pair.id}
                className="glass-card overflow-hidden border border-slate-800/80 hover:border-slate-700/80 transition-all"
              >
                {/* Pair Header */}
                <div className="p-3.5 sm:p-4 bg-slate-900/60 border-b border-slate-800/80 flex flex-col sm:flex-row sm:items-center justify-between gap-2.5 sm:gap-3">
                  <div className="flex items-center space-x-3 min-w-0">
                    <input
                      type="checkbox"
                      checked={selectedIds.includes(pair.id)}
                      onChange={() => toggleSelect(pair.id)}
                      className="w-4 h-4 rounded bg-slate-800 border-slate-700 text-emerald-500 focus:ring-emerald-500/20 cursor-pointer shrink-0"
                      aria-label={`Select duplicate pair ${pair.title}`}
                    />
                    <div className="p-2 rounded-xl bg-slate-800 text-slate-400 shrink-0">
                      {pair.media_type === 'movie' ? (
                        <Film className="w-4 h-4" />
                      ) : (
                        <Tv className="w-4 h-4" />
                      )}
                    </div>
                    <div className="min-w-0">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <h3 className="text-sm font-bold text-white tracking-tight break-words line-clamp-2 sm:line-clamp-1">
                          {pair.title}
                        </h3>
                        {pair.auto_approved && (
                          <span className="px-2 py-0.5 rounded text-[10px] font-semibold bg-emerald-500/15 text-emerald-300 border border-emerald-500/30">
                            ⚡ Auto-Approved
                          </span>
                        )}
                        {pair.edition_mismatch && (
                          <span className="px-2 py-0.5 rounded text-[10px] font-semibold bg-amber-500/15 text-amber-300 border border-amber-500/30">
                            ⚠️ Edition Mismatch
                          </span>
                        )}
                      </div>
                      <div className="flex items-center space-x-2 text-[11px] text-slate-400 font-mono mt-0.5">
                        <span className="uppercase">{pair.media_type}</span>
                        {pair.tmdb_id && <span>• TMDB: {pair.tmdb_id}</span>}
                        {pair.tvdb_id && <span>• TVDB: {pair.tvdb_id}</span>}
                      </div>
                    </div>
                  </div>

                  <div className="flex items-center justify-between sm:justify-end gap-2 w-full sm:w-auto shrink-0">
                    <span className="text-xs font-mono text-emerald-400">
                      Potential saving: {formatBytes(pair.space_saved_bytes)}
                    </span>
                    <StatusBadge status={pair.status} />
                  </div>
                </div>

                {/* Side-by-Side Comparison */}
                <div className="grid grid-cols-1 md:grid-cols-2 divide-y md:divide-y-0 md:divide-x divide-slate-800/80">
                  {/* Winner Card */}
                  <div className="p-3.5 sm:p-5 bg-emerald-950/5 flex flex-col justify-between">
                    <div>
                      <div className="flex items-center justify-between mb-3">
                        <span className="flex items-center text-xs font-bold text-emerald-400 tracking-wide uppercase">
                          <span className="w-2 h-2 rounded-full bg-emerald-400 mr-2 animate-pulse shrink-0" />
                          🏆 WINNER (Keep)
                        </span>
                        <QualityBadge
                          label={`Score: ${pair.winner?.composite_quality_score ?? 0}`}
                          variant="score"
                        />
                      </div>

                      <div className="space-y-2 text-xs">
                        <div className="text-slate-300 font-mono break-all line-clamp-2 bg-slate-950/60 p-2 rounded-lg border border-slate-800/60 text-[11px] sm:text-xs">
                          {pair.winner?.file_path}
                        </div>

                        <div className="flex flex-wrap gap-1.5 pt-1">
                          <QualityBadge
                            label={formatBytes(pair.winner?.file_size_bytes ?? 0)}
                          />
                          <QualityBadge
                            label={pair.winner?.resolution ?? 'Unknown'}
                            variant="resolution"
                          />
                          <QualityBadge
                            label={pair.winner?.hdr_format ?? 'SDR'}
                            variant="hdr"
                          />
                          <QualityBadge
                            label={pair.winner?.source_type ?? 'Source'}
                            variant="source"
                          />
                          {pair.winner?.audio_codec && (
                            <QualityBadge label={pair.winner.audio_codec} />
                          )}
                          {pair.winner?.video_codec && (
                            <QualityBadge label={pair.winner.video_codec} />
                          )}
                          {pair.winner?.custom_format_score != null && (
                            <span className="text-[11px] font-mono px-2 py-0.5 rounded bg-slate-800 text-slate-300">
                              CF: {pair.winner.custom_format_score}
                            </span>
                          )}
                          {pair.winner?.edition && (
                            <span className="text-[11px] font-mono px-2 py-0.5 rounded bg-indigo-950/60 text-indigo-300 border border-indigo-800/40">
                              {pair.winner.edition}
                            </span>
                          )}
                          {pair.winner?.audio_languages && (
                            <span className="text-[11px] font-mono px-2 py-0.5 rounded bg-teal-950/60 text-teal-300 border border-teal-800/40">
                              Audio: {pair.winner.audio_languages}
                            </span>
                          )}
                        </div>
                      </div>
                    </div>
                  </div>

                  {/* Loser Card */}
                  <div className="p-5 bg-rose-950/5 flex flex-col justify-between">
                    <div>
                      <div className="flex items-center justify-between mb-3">
                        <span className="flex items-center text-xs font-bold text-rose-400 tracking-wide uppercase">
                          <span className="w-2 h-2 rounded-full bg-rose-400 mr-2" />
                          ❌ LOSER (Delete / Seed-Lock)
                        </span>
                        <QualityBadge
                          label={`Score: ${pair.loser?.composite_quality_score ?? 0}`}
                        />
                      </div>

                      <div className="space-y-2 text-xs">
                        <div className="text-slate-400 font-mono break-all line-clamp-2 bg-slate-950/60 p-2 rounded-lg border border-slate-800/60">
                          {pair.loser?.file_path}
                        </div>

                        <div className="flex flex-wrap gap-1.5 pt-1">
                          <QualityBadge
                            label={formatBytes(pair.loser?.file_size_bytes ?? 0)}
                          />
                          <QualityBadge
                            label={pair.loser?.resolution ?? 'Unknown'}
                            variant="resolution"
                          />
                          <QualityBadge
                            label={pair.loser?.hdr_format ?? 'SDR'}
                            variant="hdr"
                          />
                          <QualityBadge
                            label={pair.loser?.source_type ?? 'Source'}
                            variant="source"
                          />
                          {pair.loser?.audio_codec && (
                            <QualityBadge label={pair.loser.audio_codec} />
                          )}
                          {pair.loser?.video_codec && (
                            <QualityBadge label={pair.loser.video_codec} />
                          )}
                          {pair.loser?.custom_format_score != null && (
                            <span className="text-[11px] font-mono px-2 py-0.5 rounded bg-slate-800 text-slate-300">
                              CF: {pair.loser.custom_format_score}
                            </span>
                          )}
                          {pair.loser?.audio_languages && (
                            <span className="text-[11px] font-mono px-2 py-0.5 rounded bg-teal-950/60 text-teal-300 border border-teal-800/40">
                              Audio: {pair.loser.audio_languages}
                            </span>
                          )}
                          {pair.loser?.is_hardlinked && (
                            <span className="inline-flex items-center text-[11px] font-mono px-2 py-0.5 rounded bg-blue-950/60 text-blue-300 border border-blue-800/40">
                              <Link className="w-3 h-3 mr-1" /> Hardlinked
                            </span>
                          )}
                        </div>
                      </div>
                    </div>
                  </div>
                </div>

                {/* Card Action Controls */}
                <div className="p-3 sm:px-5 sm:py-3 bg-slate-900/40 border-t border-slate-800/80 flex flex-col sm:flex-row sm:items-center justify-between gap-2.5 sm:gap-3">
                  <div className="grid grid-cols-2 sm:flex sm:items-center gap-2">
                    <button
                      onClick={() => handleSwap(pair.id)}
                      className="flex items-center justify-center space-x-1.5 px-3 py-2 sm:py-1.5 rounded-xl bg-slate-800 hover:bg-slate-700 text-slate-200 text-xs font-medium transition-colors min-h-[40px] sm:min-h-0"
                      title="Swap Winner and Loser"
                    >
                      <ArrowRightLeft className="w-3.5 h-3.5 shrink-0" />
                      <span>Swap Winner</span>
                    </button>
                    <button
                      onClick={() => handleIgnore(pair.id)}
                      className="flex items-center justify-center space-x-1.5 px-3 py-2 sm:py-1.5 rounded-xl bg-slate-800 hover:bg-slate-700 text-slate-400 hover:text-slate-200 text-xs font-medium transition-colors min-h-[40px] sm:min-h-0"
                      title="Ignore this pair"
                    >
                      <EyeOff className="w-3.5 h-3.5 shrink-0" />
                      <span>Ignore</span>
                    </button>
                  </div>

                  <div className="grid grid-cols-2 sm:flex sm:items-center gap-2">
                    <button
                      onClick={() => handleForceDelete(pair)}
                      className="flex items-center justify-center space-x-1.5 px-3 py-2 sm:py-1.5 rounded-xl bg-rose-500/10 hover:bg-rose-500/20 text-rose-400 border border-rose-500/20 text-xs font-medium transition-colors min-h-[40px] sm:min-h-0"
                      title="Bypass Seeding Retention & Force Delete"
                    >
                      <Trash2 className="w-3.5 h-3.5 shrink-0" />
                      <span>Force Delete</span>
                    </button>
                    <button
                      onClick={() => handleApprove(pair.id)}
                      className="flex items-center justify-center space-x-1.5 px-3 sm:px-4 py-2 sm:py-1.5 rounded-xl bg-emerald-600 hover:bg-emerald-500 text-white text-xs font-semibold shadow-md shadow-emerald-950/40 transition-colors min-h-[40px] sm:min-h-0"
                    >
                      <Check className="w-3.5 h-3.5 shrink-0" />
                      <span>Approve Decision</span>
                    </button>
                  </div>
                </div>
              </div>
            ))}

            {/* Pagination Controls */}
            {data.pages > 1 && (
              <div className="flex flex-col sm:flex-row items-center justify-between gap-3 p-3.5 sm:p-4 glass-card">
                <span className="text-xs text-slate-400 text-center sm:text-left">
                  Showing page <span className="font-bold text-white">{data.page}</span> of{' '}
                  <span className="font-bold text-white">{data.pages}</span> ({data.total} total)
                </span>
                <div className="flex items-center space-x-2">
                  <button
                    onClick={() => setPage((p) => Math.max(1, p - 1))}
                    disabled={data.page <= 1}
                    className="p-2 rounded-lg bg-slate-800 text-slate-300 disabled:opacity-40 disabled:cursor-not-allowed hover:bg-slate-700 transition-colors min-h-[38px] min-w-[38px] flex items-center justify-center"
                    aria-label="Previous Page"
                  >
                    <ChevronLeft className="w-4 h-4" />
                  </button>
                  <button
                    onClick={() => setPage((p) => Math.min(data.pages, p + 1))}
                    disabled={data.page >= data.pages}
                    className="p-2 rounded-lg bg-slate-800 text-slate-300 disabled:opacity-40 disabled:cursor-not-allowed hover:bg-slate-700 transition-colors min-h-[38px] min-w-[38px] flex items-center justify-center"
                    aria-label="Next Page"
                  >
                    <ChevronRight className="w-4 h-4" />
                  </button>
                </div>
              </div>
            )}
          </div>
        )}
      </div>

      {/* Confirmation Modal */}
      <ConfirmDialog
        isOpen={confirmDialog.isOpen}
        title={confirmDialog.title}
        message={confirmDialog.message}
        isDestructive={confirmDialog.isDestructive}
        onConfirm={confirmDialog.onConfirm}
        onCancel={() => setConfirmDialog((prev) => ({ ...prev, isOpen: false }))}
      />
    </div>
  );
};
