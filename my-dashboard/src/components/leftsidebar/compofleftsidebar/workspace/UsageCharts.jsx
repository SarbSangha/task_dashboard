// Usage dashboard charts for Tools.jsx (MNT-005, round 10: moved out unchanged).
import {
  formatUsageNumber,
  formatUsageDate,
  formatUsageDateTime,
  formatUsageShortDate,
  getUsageAxisLabelLines,
  getUsageChartAxisMax,
  getUsageUserLabel,
  USAGE_USER_CHART_COLORS,
} from './usageHelpers';

export function UsageCreditsLineChart({ data = [], loading = false }) {
  if (loading) {
    return <div className="it-usage-chart-empty">Loading credit trend...</div>;
  }

  if (!data.length) {
    return <div className="it-usage-chart-empty">No credit burn found for the selected dates.</div>;
  }

  const width = 760;
  const height = 280;
  const padding = { top: 20, right: 18, bottom: 38, left: 74 };
  const plotWidth = width - padding.left - padding.right;
  const plotHeight = height - padding.top - padding.bottom;
  const hasPositiveValues = data.some((item) => Number(item.creditsBurned || 0) > 0);
  const maxValue = hasPositiveValues
    ? getUsageChartAxisMax(data.map((item) => Number(item.creditsBurned || 0)), 1)
    : 1;
  const xStep = data.length === 1 ? 0 : plotWidth / (data.length - 1);

  const points = data.map((item, index) => {
    const creditsBurned = Number(item.creditsBurned || 0);
    const x = data.length === 1 ? padding.left + (plotWidth / 2) : padding.left + (index * xStep);
    const y = padding.top + plotHeight - ((creditsBurned / maxValue) * plotHeight);
    return {
      ...item,
      creditsBurned,
      x,
      y,
    };
  });

  const linePath = points.map((point, index) => `${index === 0 ? 'M' : 'L'} ${point.x} ${point.y}`).join(' ');
  const areaPath = points.length
    ? `${linePath} L ${points[points.length - 1].x} ${padding.top + plotHeight} L ${points[0].x} ${padding.top + plotHeight} Z`
    : '';
  const yTicks = Array.from({ length: 4 }, (_, index) => {
    const ratio = (3 - index) / 3;
    return {
      key: `tick-${index}`,
      value: hasPositiveValues ? maxValue * ratio : 0,
      y: padding.top + plotHeight - (ratio * plotHeight),
    };
  });
  const labelStride = data.length <= 7 ? 1 : Math.ceil(data.length / 6);

  return (
    <div className="it-usage-line-chart" role="img" aria-label="Line chart showing credits burned by date">
      <svg viewBox={`0 0 ${width} ${height}`} preserveAspectRatio="none">
        <defs>
          <linearGradient id="usageCreditsAreaFill" x1="0" x2="0" y1="0" y2="1">
            <stop offset="0%" stopColor="var(--tools-chart-line)" stopOpacity="0.35" />
            <stop offset="100%" stopColor="var(--tools-chart-line)" stopOpacity="0.03" />
          </linearGradient>
        </defs>

        {yTicks.map((tick) => (
          <g key={tick.key}>
            <line
              x1={padding.left}
              y1={tick.y}
              x2={width - padding.right}
              y2={tick.y}
              className="it-usage-line-grid"
            />
            <text x={padding.left - 12} y={tick.y + 4} textAnchor="end" className="it-usage-line-axis-label">
              {formatUsageNumber(tick.value)}
            </text>
          </g>
        ))}

        <line
          x1={padding.left}
          y1={padding.top + plotHeight}
          x2={width - padding.right}
          y2={padding.top + plotHeight}
          className="it-usage-line-axis"
        />

        {areaPath && <path d={areaPath} className="it-usage-line-area" />}
        <path d={linePath} className="it-usage-line-path" />

        {points.map((point, index) => (
          <g key={`usage-point-${point.date}-${index}`}>
            <circle cx={point.x} cy={point.y} r="4.5" className="it-usage-line-point" />
            <title>{`${formatUsageDate(point.date)}: ${formatUsageNumber(point.creditsBurned)} credits`}</title>
          </g>
        ))}

        {points.map((point, index) => {
          const shouldRenderLabel = index === 0 || index === points.length - 1 || index % labelStride === 0;
          if (!shouldRenderLabel) return null;
          return (
            <text
              key={`usage-label-${point.date}-${index}`}
              x={point.x}
              y={height - 12}
              textAnchor="middle"
              className="it-usage-line-axis-label"
            >
              {formatUsageShortDate(point.date)}
            </text>
          );
        })}
      </svg>
    </div>
  );
}

export function UsageCreditsBarChart({ data = [], loading = false }) {
  if (loading) {
    return <div className="it-usage-chart-empty">Loading user credit bars...</div>;
  }

  if (!data.length) {
    return <div className="it-usage-chart-empty">No user credit burn found for the selected filter.</div>;
  }

  const maxValue = getUsageChartAxisMax(data.map((item) => Number(item.creditsBurned || 0)), 1);

  return (
    <div className="it-usage-user-bars" role="img" aria-label="Bar graph showing credits burned by user">
      {data.map((entry) => {
        const widthPercent = maxValue > 0 ? (Number(entry.creditsBurned || 0) / maxValue) * 100 : 0;
        const visibleWidth = entry.creditsBurned > 0 ? Math.max(widthPercent, 5) : 0;
        const label = getUsageUserLabel(entry);
        const emailLabel = entry.userName && entry.userEmail && entry.userName !== entry.userEmail ? entry.userEmail : '';

        return (
          <div key={entry.key} className="it-usage-user-bar-row">
            <div className="it-usage-user-bar-head">
              <div className="it-usage-user-bar-labels">
                <strong title={label}>{label}</strong>
                {emailLabel && <small title={emailLabel}>{emailLabel}</small>}
              </div>
              <span>{formatUsageNumber(entry.creditsBurned)} credits</span>
            </div>
            <div className="it-usage-user-bar-track">
              <div className="it-usage-user-bar-fill" style={{ width: `${visibleWidth}%` }} />
            </div>
            <div className="it-usage-user-bar-meta">
              <small>{entry.generateClicks} clicks</small>
              <small>{formatUsageDateTime(entry.lastEventAt)}</small>
            </div>
          </div>
        );
      })}
    </div>
  );
}

export function UsageDailyBarChart({ data = [], loading = false }) {
  if (loading) {
    return <div className="it-usage-chart-empty">Loading daily consumption bars...</div>;
  }

  if (!data.length) {
    return <div className="it-usage-chart-empty">No day-level consumption found for the selected dates.</div>;
  }

  const width = 760;
  const height = 300;
  const padding = { top: 20, right: 18, bottom: 46, left: 74 };
  const plotWidth = width - padding.left - padding.right;
  const plotHeight = height - padding.top - padding.bottom;
  const maxValue = getUsageChartAxisMax(data.map((item) => Number(item.creditsBurned || 0)), 1);
  // Round 11 (BUG-R11-F2-02): every day fits the plot. A 28-unit minimum bar in the fixed
  // 760-wide view fitted only 16 days - a 30-day range silently lost its newest 14 days. Bars
  // and gaps now shrink with the number of days; narrow bars drop their value label (the
  // hover title keeps it) and date labels are thinned to about 16.
  const gap = data.length > 1 ? (data.length > 120 ? 0 : data.length > 60 ? 1 : data.length > 30 ? 3 : data.length > 16 ? 6 : 14) : 0;
  const barWidth = Math.max(0.2, Math.min(72, (plotWidth - (gap * Math.max(data.length - 1, 0))) / Math.max(data.length, 1)));
  const totalBarsWidth = (barWidth * data.length) + (gap * Math.max(data.length - 1, 0));
  const startX = padding.left + Math.max((plotWidth - totalBarsWidth) / 2, 0);
  const showValueLabels = barWidth >= 24;
  const dateLabelEvery = Math.max(1, Math.ceil(data.length / 16));

  const bars = data.map((item, index) => {
    const creditsBurned = Number(item.creditsBurned || 0);
    const barHeight = maxValue > 0 ? (creditsBurned / maxValue) * plotHeight : 0;
    const x = startX + (index * (barWidth + gap));
    const y = padding.top + plotHeight - barHeight;
    return {
      ...item,
      creditsBurned,
      x,
      y,
      barHeight,
    };
  });

  const yTicks = Array.from({ length: 4 }, (_, index) => {
    const ratio = (3 - index) / 3;
    return {
      key: `day-bar-tick-${index}`,
      value: maxValue * ratio,
      y: padding.top + plotHeight - (ratio * plotHeight),
    };
  });
  const minimumLabelY = padding.top + 12;

  return (
    <div className="it-usage-line-chart" role="img" aria-label="Bar chart showing daily credit consumption">
      <svg viewBox={`0 0 ${width} ${height}`} preserveAspectRatio="none">
        <defs>
          <linearGradient id="usageDayBarFill" x1="0" x2="0" y1="0" y2="1">
            <stop offset="0%" stopColor="var(--tools-chart-bar-start)" stopOpacity="0.95" />
            <stop offset="100%" stopColor="var(--tools-chart-bar-end)" stopOpacity="0.88" />
          </linearGradient>
        </defs>

        {yTicks.map((tick) => (
          <g key={tick.key}>
            <line
              x1={padding.left}
              y1={tick.y}
              x2={width - padding.right}
              y2={tick.y}
              className="it-usage-line-grid"
            />
            <text x={padding.left - 12} y={tick.y + 4} textAnchor="end" className="it-usage-line-axis-label">
              {formatUsageNumber(tick.value)}
            </text>
          </g>
        ))}

        <line
          x1={padding.left}
          y1={padding.top + plotHeight}
          x2={width - padding.right}
          y2={padding.top + plotHeight}
          className="it-usage-line-axis"
        />

        {bars.map((bar, index) => (
          <g key={`daily-bar-${bar.date}-${index}`}>
            <rect
              x={bar.x}
              y={bar.y}
              width={barWidth}
              height={Math.max(bar.barHeight, 0)}
              rx={Math.min(10, barWidth / 2)}
              className="it-usage-day-bar"
            />
            {showValueLabels && (
              <text
                x={bar.x + (barWidth / 2)}
                y={Math.max(bar.y - 14, minimumLabelY)}
                textAnchor="middle"
                className="it-usage-line-axis-label"
              >
                {formatUsageNumber(bar.creditsBurned)}
              </text>
            )}
            {(index % dateLabelEvery === 0 || index === bars.length - 1) && (
              <text
                x={bar.x + (barWidth / 2)}
                y={height - 14}
                textAnchor="middle"
                className="it-usage-line-axis-label"
              >
                {formatUsageShortDate(bar.date)}
              </text>
            )}
            <title>{`${formatUsageDate(bar.date)}: ${formatUsageNumber(bar.creditsBurned)} credits`}</title>
          </g>
        ))}
      </svg>
    </div>
  );
}

export function UsageSingleDayUserBarChart({ data = [], selectedDate = '', loading = false }) {
  if (loading) {
    return <div className="it-usage-chart-empty">Loading daily user credit chart...</div>;
  }

  if (!data.length) {
    return <div className="it-usage-chart-empty">No user credit burn found for {formatUsageDate(selectedDate)}.</div>;
  }

  const width = Math.max(760, 150 + (data.length * 96));
  const height = 390;
  const padding = { top: 22, right: 18, bottom: 132, left: 74 };
  const plotWidth = width - padding.left - padding.right;
  const plotHeight = height - padding.top - padding.bottom;
  const maxValue = getUsageChartAxisMax(data.map((item) => Number(item.creditsBurned || 0)), 1);
  const gap = data.length > 1 ? 16 : 0;
  const barWidth = Math.max(34, Math.min(58, (plotWidth - (gap * Math.max(data.length - 1, 0))) / Math.max(data.length, 1)));
  const totalBarsWidth = (barWidth * data.length) + (gap * Math.max(data.length - 1, 0));
  const startX = padding.left + Math.max((plotWidth - totalBarsWidth) / 2, 0);

  const yTicks = Array.from({ length: 4 }, (_, index) => {
    const ratio = (3 - index) / 3;
    return {
      key: `single-day-user-tick-${index}`,
      value: maxValue * ratio,
      y: padding.top + plotHeight - (ratio * plotHeight),
    };
  });

  return (
    <div className="it-usage-scroll-chart">
      <div className="it-usage-line-chart" role="img" aria-label="Bar chart showing credits burned by user for the selected day">
        <svg
          viewBox={`0 0 ${width} ${height}`}
          preserveAspectRatio="xMinYMin meet"
          style={{ width: `${width}px`, height: `${height}px` }}
        >
          {yTicks.map((tick) => (
            <g key={tick.key}>
              <line
                x1={padding.left}
                y1={tick.y}
                x2={width - padding.right}
                y2={tick.y}
                className="it-usage-line-grid"
              />
              <text x={padding.left - 12} y={tick.y + 4} textAnchor="end" className="it-usage-line-axis-label">
                {formatUsageNumber(tick.value)}
              </text>
            </g>
          ))}

          <line
            x1={padding.left}
            y1={padding.top + plotHeight}
            x2={width - padding.right}
            y2={padding.top + plotHeight}
            className="it-usage-line-axis"
          />

          {data.map((userEntry, index) => {
            const creditsBurned = Number(userEntry.creditsBurned || 0);
            const barHeight = maxValue > 0 ? (creditsBurned / maxValue) * plotHeight : 0;
            const x = startX + (index * (barWidth + gap));
            const y = padding.top + plotHeight - barHeight;
            const labelLines = getUsageAxisLabelLines(userEntry.label, 12, 2);

            return (
              <g key={`single-day-user-bar-${userEntry.key}-${index}`}>
                <rect
                  x={x}
                  y={y}
                  width={barWidth}
                  height={Math.max(barHeight, 0)}
                  rx="10"
                  fill={USAGE_USER_CHART_COLORS[index % USAGE_USER_CHART_COLORS.length]}
                  className="it-usage-day-bar"
                >
                  <title>{`${userEntry.label}: ${formatUsageNumber(creditsBurned)} credits on ${formatUsageDate(selectedDate)}`}</title>
                </rect>
                <text
                  x={x + (barWidth / 2)}
                  y={Math.max(y - 8, padding.top + 10)}
                  textAnchor="middle"
                  className="it-usage-line-axis-label"
                >
                  {formatUsageNumber(creditsBurned)}
                </text>
                <text
                  x={x + (barWidth / 2)}
                  y={height - padding.bottom + 20}
                  textAnchor="middle"
                  className="it-usage-line-axis-label"
                  aria-label={userEntry.label}
                >
                  {labelLines.map((line, lineIndex) => (
                    <tspan
                      key={`${userEntry.key}-label-${lineIndex}`}
                      x={x + (barWidth / 2)}
                      dy={lineIndex === 0 ? 0 : 14}
                    >
                      {line}
                    </tspan>
                  ))}
                </text>
              </g>
            );
          })}
        </svg>
      </div>
    </div>
  );
}
