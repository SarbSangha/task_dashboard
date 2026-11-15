import React, { useMemo, useState } from 'react';
import { useQuery, keepPreviousData } from '@tanstack/react-query';
import {
  AreaChart, Area, BarChart, Bar, PieChart, Pie, Cell,
  XAxis, YAxis, CartesianGrid, Tooltip, Legend,
} from 'recharts';
import { reportsAPI, downloadBlobResponse } from '../../../services/reports';
import { useChartTheme } from '../hooks/useChartTheme';
import SectionHeader from '../primitives/SectionHeader';
import KpiCard from '../primitives/KpiCard';
import InsightBanner from '../primitives/InsightBanner';
import ChartFrame, { ChartTooltip } from '../primitives/ChartFrame';
import DataTable from '../primitives/DataTable';
import { formatNumber, formatFull, formatDayLabel, formatHour, initialsOf } from '../utils/format';
import { normalizeAvatarSrc } from '../../../utils/avatar';

const UserCell = ({ row }) => (
  <span className="rpt-user-cell">
    {row.avatar
      ? <img className="rpt-user-av" src={normalizeAvatarSrc(row.avatar)} alt="" />
      : <span className="rpt-user-av">{initialsOf(row.name)}</span>}
    <span>{row.name}</span>
  </span>
);

const ChatGPTAnalytics = ({ filters, onOpenUser, onAddToCanvas }) => {
  const theme = useChartTheme();

  const summaryQ = useQuery({ queryKey: ['reports', 'chatgpt', 'summary', filters], queryFn: () => reportsAPI.chatgptSummary(filters), placeholderData: keepPreviousData, staleTime: 60_000 });
  const trendsQ = useQuery({ queryKey: ['reports', 'chatgpt', 'trends', filters], queryFn: () => reportsAPI.chatgptTrends(filters), placeholderData: keepPreviousData, staleTime: 60_000 });
  const usersQ = useQuery({ queryKey: ['reports', 'chatgpt', 'users', filters], queryFn: () => reportsAPI.chatgptUsers({ ...filters, limit: 100 }), placeholderData: keepPreviousData, staleTime: 60_000 });

  const [accountUsageBusy, setAccountUsageBusy] = useState(false);
  const [accountUsageError, setAccountUsageError] = useState('');
  const downloadAccountUsage = async () => {
    if (accountUsageBusy) return;
    setAccountUsageBusy(true);
    setAccountUsageError('');
    try {
      const { start, end, account, department, user } = filters || {};
      const res = await reportsAPI.chatgptAccountUsageWorkbook({ start, end, account, department, user });
      const span = start && end && start !== end ? `${start}_to_${end}` : (start || end || 'today');
      downloadBlobResponse(res, `ChatGPT-Account-Usage_${span}.xlsx`);
    } catch (err) {
      // A blob request's error body is a Blob too - read the server's message out of it.
      let detail = '';
      try { detail = JSON.parse(await err?.response?.data?.text?.())?.detail || ''; } catch { /* not JSON */ }
      setAccountUsageError(detail || (err?.response?.status === 403
        ? 'You need admin access to download this report.'
        : 'Could not generate the report. Please try again.'));
    } finally {
      setAccountUsageBusy(false);
    }
  };

  const k = summaryQ.data?.kpis || {};
  const trends = trendsQ.data || {};
  const users = usersQ.data?.users || [];

  const topUser = users[0];
  const topModel = useMemo(() => {
    const list = trends.byModel || [];
    const total = list.reduce((s, m) => s + m.conversations, 0);
    if (!list.length || !total) return null;
    return { ...list[0], share: Math.round((list[0].conversations / total) * 100) };
  }, [trends.byModel]);

  const columns = [
    { key: 'rank', label: '#', sortable: false, render: (r) => <span className={`rpt-rank ${r.rank <= 3 ? 'top' : ''}`}>{r.rank}</span> },
    { key: 'name', label: 'User', render: (r) => <UserCell row={r} /> },
    { key: 'department', label: 'Department', render: (r) => <span className="rpt-pill muted">{r.department}</span> },
    { key: 'conversations', label: 'Conversations', num: true, render: (r) => formatNumber(r.conversations) },
    { key: 'prompts', label: 'Prompts', num: true, render: (r) => formatNumber(r.prompts) },
    { key: 'avgDepth', label: 'Avg depth', num: true, render: (r) => formatFull(r.avgDepth) },
  ];

  return (
    <div>
      <SectionHeader
        title="ChatGPT Intelligence"
        subtitle="Conversational-AI adoption, model mix and prompt activity from captured ChatGPT usage. Billed tokens are not metered by the capture layer — volume metrics reflect conversations, prompts and responses."
      >
        <div style={{ display: 'flex', flexDirection: 'column', alignItems: 'flex-end', gap: 4 }}>
          <button
            type="button"
            className="rpt-workbook-btn"
            onClick={downloadAccountUsage}
            disabled={accountUsageBusy}
            title="Excel: which people used each ChatGPT account, and how much — for the Date, Account, Department and User filters above"
          >
            <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
              <path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4" /><polyline points="7 10 12 15 17 10" /><line x1="12" y1="15" x2="12" y2="3" />
            </svg>
            {accountUsageBusy ? 'Generating…' : 'Download account usage'}
          </button>
          {accountUsageError && <span className="rpt-error" style={{ margin: 0, fontSize: 12 }}>{accountUsageError}</span>}
        </div>
      </SectionHeader>

      {summaryQ.isError ? (
        <div className="rpt-error">Failed to load ChatGPT summary: {summaryQ.error?.response?.data?.detail || summaryQ.error?.message}</div>
      ) : (
        <>
          {topUser && (
            <InsightBanner
              recommendation={
                topModel
                  ? `${topModel.model} accounts for ${topModel.share}% of conversations — confirm it matches your cost/capability policy and route routine work to lower-cost models where suitable.`
                  : 'Broaden ChatGPT adoption beyond current heavy users and standardise prompting practices.'
              }
            >
              ChatGPT ran <b>{formatFull(k.conversations?.value)}</b> conversations{' '}
              {k.conversations?.deltaPct != null && (<>(<b>{k.conversations.deltaPct > 0 ? '+' : ''}{k.conversations.deltaPct}%</b> vs prior period) </>)}
              from <b>{formatNumber(k.uniqueUsers?.value)}</b> users, averaging{' '}
              <b>{formatFull(k.avgPromptsPerConversation?.value)}</b> prompts each.{' '}
              {topModel && <><b>{topModel.model}</b> is the dominant model (<b>{topModel.share}%</b>). </>}
              {topUser && <><b>{topUser.name}</b> leads with <b>{formatNumber(topUser.conversations)}</b> conversations.</>}
            </InsightBanner>
          )}

          <div className="rpt-kpi-grid">
            <KpiCard label="ChatGPT Users" metric={k.uniqueUsers} />
            <KpiCard label="Conversations" metric={k.conversations} />
            <KpiCard label="Prompts Sent" metric={k.prompts} />
            <KpiCard label="Responses" metric={k.responses} />
            <KpiCard label="Avg Prompts / Chat" metric={k.avgPromptsPerConversation} format="full" />
          </div>

          <div className="rpt-grid cols-2">
            <ChartFrame title="Conversation volume trend" blockKind="live-cg-trend" onAddToCanvas={onAddToCanvas} hint="Daily" height={250}>
              <AreaChart data={trends.daily || []} margin={{ top: 8, right: 12, bottom: 0, left: -8 }}>
                <defs>
                  <linearGradient id="cgTrend" x1="0" y1="0" x2="0" y2="1">
                    <stop offset="0%" stopColor={theme.success} stopOpacity={0.4} />
                    <stop offset="100%" stopColor={theme.success} stopOpacity={0} />
                  </linearGradient>
                </defs>
                <CartesianGrid stroke={theme.grid} vertical={false} />
                <XAxis dataKey="date" tickFormatter={formatDayLabel} tick={{ fill: theme.axis, fontSize: 11 }} tickLine={false} axisLine={{ stroke: theme.grid }} minTickGap={24} />
                <YAxis tick={{ fill: theme.axis, fontSize: 11 }} tickLine={false} axisLine={false} width={38} tickFormatter={formatNumber} />
                <Tooltip content={<ChartTooltip labelFormatter={formatDayLabel} />} />
                <Area type="monotone" name="Conversations" dataKey="conversations" stroke={theme.success} strokeWidth={2} fill="url(#cgTrend)" isAnimationActive={false} />
              </AreaChart>
            </ChartFrame>

            <ChartFrame title="Model mix" blockKind="live-cg-models" onAddToCanvas={onAddToCanvas} hint="Share of conversations" height={250}>
              <PieChart>
                <Pie data={trends.byModel || []} dataKey="conversations" nameKey="model" innerRadius={52} outerRadius={82} paddingAngle={2} isAnimationActive={false}>
                  {(trends.byModel || []).map((entry, i) => <Cell key={i} fill={theme.series[i % theme.series.length]} />)}
                </Pie>
                <Legend wrapperStyle={{ fontSize: 11, color: theme.text }} />
                <Tooltip content={<ChartTooltip />} />
              </PieChart>
            </ChartFrame>

            <ChartFrame title="Conversations by department" blockKind="live-cg-dept" onAddToCanvas={onAddToCanvas} hint="Top teams" height={240}>
              <BarChart data={(trends.byDepartment || []).slice(0, 8)} layout="vertical" margin={{ top: 4, right: 16, bottom: 0, left: 8 }}>
                <CartesianGrid stroke={theme.grid} horizontal={false} />
                <XAxis type="number" tick={{ fill: theme.axis, fontSize: 11 }} tickLine={false} axisLine={false} tickFormatter={formatNumber} />
                <YAxis type="category" dataKey="department" tick={{ fill: theme.axis, fontSize: 11 }} tickLine={false} axisLine={false} width={96} />
                <Tooltip cursor={{ fill: theme.grid }} content={<ChartTooltip />} />
                <Bar dataKey="conversations" name="Conversations" fill={theme.indigo} radius={[0, 5, 5, 0]} isAnimationActive={false} />
              </BarChart>
            </ChartFrame>

            <ChartFrame title="Peak usage hours" blockKind="live-cg-hours" onAddToCanvas={onAddToCanvas} hint="Conversations by hour" height={240}>
              <BarChart data={trends.byHour || []} margin={{ top: 4, right: 12, bottom: 0, left: -8 }}>
                <CartesianGrid stroke={theme.grid} vertical={false} />
                <XAxis dataKey="hour" tickFormatter={formatHour} tick={{ fill: theme.axis, fontSize: 10 }} tickLine={false} axisLine={{ stroke: theme.grid }} interval={1} />
                <YAxis tick={{ fill: theme.axis, fontSize: 11 }} tickLine={false} axisLine={false} width={34} tickFormatter={formatNumber} />
                <Tooltip cursor={{ fill: theme.grid }} content={<ChartTooltip labelFormatter={(h) => `${formatHour(h)} hour`} />} />
                <Bar dataKey="conversations" name="Conversations" fill={theme.info} radius={[4, 4, 0, 0]} isAnimationActive={false} />
              </BarChart>
            </ChartFrame>
          </div>

          <div style={{ marginTop: 20 }}>
            <div className="rpt-card-head">
              <h3 className="rpt-card-title" style={{ fontSize: 14 }}>ChatGPT user leaderboard</h3>
              <span className="rpt-card-hint">{users.length} users</span>
            </div>
            <DataTable
              columns={columns}
              rows={users}
              initialSort="conversations"
              onRowClick={onOpenUser ? (row) => onOpenUser(row.userId, row.name) : undefined}
            />
          </div>
        </>
      )}
    </div>
  );
};

export default ChatGPTAnalytics;
