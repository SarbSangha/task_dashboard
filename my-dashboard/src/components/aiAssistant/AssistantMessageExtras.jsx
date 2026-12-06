// RMW AI answers: markdown whose "rmw-output://<tool>/<id>" links open the stored
// generation (a fresh link from the Generation Log's own endpoint), and a
// "Download Excel" button for answers built from a Usage & Spend lookup.
import { useState } from 'react';
import ReactMarkdown, { defaultUrlTransform } from 'react-markdown';
import remarkGfm from 'remark-gfm';
import { creditReportAPI, downloadBlobResponse } from '../../services/reports';
import { safeHref } from '../../utils/safeUrl';

const OUTPUT_LINK_RE = /^rmw-output:\/\/([^/]+)\/(\d+)$/;

const keepOutputLinks = (url) => (OUTPUT_LINK_RE.test(url) ? url : defaultUrlTransform(url));

function OutputLink({ tool, id, children }) {
  const [state, setState] = useState('idle');
  const open = async (event) => {
    event.preventDefault();
    // Opened before the request so the browser doesn't treat it as a pop-up.
    const tab = window.open('', '_blank');
    if (tab) tab.opener = null; // SEC-038: the opened page can't navigate the dashboard
    setState('loading');
    try {
      const data = await creditReportAPI.outputUrl(decodeURIComponent(tool), id);
      const target = safeHref(data?.url); // http(s) only (SEC-015)
      if (!target) throw new Error('unsafe output url');
      if (tab) tab.location.href = target;
      else window.open(target, '_blank', 'noopener');
      setState('idle');
    } catch {
      if (tab) tab.close();
      setState('missing');
    }
  };
  return (
    <a href="#open-output" onClick={open} className="assistant-output-link" title="Open the stored output">
      {children}
      {state === 'loading' ? ' …' : state === 'missing' ? ' (no stored file)' : ''}
    </a>
  );
}

const markdownComponents = {
  a: ({ href, children }) => {
    const match = OUTPUT_LINK_RE.exec(href || '');
    if (match) return <OutputLink tool={match[1]} id={match[2]}>{children}</OutputLink>;
    return <a href={safeHref(href)} target="_blank" rel="noopener noreferrer">{children}</a>;
  },
  // Round 9 (SEC-F4-01): never auto-load an image from an answer. A prompt-
  // injected answer could put dashboard data into an image URL the browser
  // fetches without any click. RMW AI never needs images (outputs are links), so
  // an image becomes a plain link the user can choose to open.
  img: ({ src, alt }) => (
    <a href={safeHref(src)} target="_blank" rel="noopener noreferrer nofollow">
      {alt ? `[image: ${alt}]` : '[image]'}
    </a>
  ),
};

export function AssistantMarkdown({ text }) {
  return (
    <ReactMarkdown remarkPlugins={[remarkGfm]} urlTransform={keepOutputLinks} components={markdownComponents}>
      {text}
    </ReactMarkdown>
  );
}

export function AssistantExportButton({ exportParams }) {
  const [state, setState] = useState('idle');
  const [reason, setReason] = useState('');
  if (!exportParams) return null;
  const download = async () => {
    setState('loading');
    try {
      const params = Object.fromEntries(Object.entries(exportParams)
        .filter(([k, v]) => k !== 'label' && v !== null && v !== undefined && v !== ''));
      // The interactive dashboard, as Usage & Spend downloads it: the answer's
      // filters are its starting filter values (macro-enabled .xlsm).
      const res = await creditReportAPI.exportXlsx({ ...params, version: 'dashboard', format: 'xlsx' });
      downloadBlobResponse(res, `RMW-AI-Dashboard_${params.start || ''}_to_${params.end || ''}.xlsm`);
      setState('idle');
    } catch (error) {
      const status = error?.response?.status;
      // A blob request's error body is a Blob: read the server's reason from it.
      let detail = '';
      try {
        detail = JSON.parse(await error?.response?.data?.text?.())?.detail || '';
      } catch {
        // not a JSON error body
      }
      setReason(typeof detail === 'string' ? detail : '');
      setState(status === 403 ? 'denied' : 'failed');
    }
  };
  return (
    <div className="assistant-export">
      <button type="button" className="assistant-export-button" onClick={download} disabled={state === 'loading'}>
        {state === 'loading' ? 'Preparing dashboard…' : 'Download Excel dashboard'}
      </button>
      <span className="assistant-export-note">
        {state === 'denied' ? 'You need Usage & Spend access to download this.'
          : state === 'failed' ? (reason || 'The download failed. Please try again.')
            : `${exportParams.label || 'Usage & Spend'} · ${exportParams.start} to ${exportParams.end}`}
      </span>
    </div>
  );
}
