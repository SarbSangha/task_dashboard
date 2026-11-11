// RMW AI answers: markdown whose "rmw-output://<tool>/<id>" links open the stored
// generation (a fresh link from the Generation Log's own endpoint), and a
// "Download Excel" button for answers built from a Usage & Spend lookup.
import { useState } from 'react';
import ReactMarkdown, { defaultUrlTransform } from 'react-markdown';
import remarkGfm from 'remark-gfm';
import { creditReportAPI, downloadBlobResponse } from '../../services/reports';

const OUTPUT_LINK_RE = /^rmw-output:\/\/([^/]+)\/(\d+)$/;

const keepOutputLinks = (url) => (OUTPUT_LINK_RE.test(url) ? url : defaultUrlTransform(url));

function OutputLink({ tool, id, children }) {
  const [state, setState] = useState('idle');
  const open = async (event) => {
    event.preventDefault();
    // Opened before the request so the browser doesn't treat it as a pop-up.
    const tab = window.open('', '_blank');
    setState('loading');
    try {
      const data = await creditReportAPI.outputUrl(decodeURIComponent(tool), id);
      if (tab) tab.location.href = data.url;
      else window.open(data.url, '_blank', 'noopener');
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
    return <a href={href} target="_blank" rel="noopener noreferrer">{children}</a>;
  },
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
  if (!exportParams) return null;
  const download = async () => {
    setState('loading');
    try {
      const { label, ...filters } = exportParams;
      const params = Object.fromEntries(Object.entries(filters).filter(([, v]) => v !== null && v !== undefined && v !== ''));
      const res = await creditReportAPI.exportXlsx(params);
      downloadBlobResponse(res, `RMW usage ${label || ''} ${params.start || ''} to ${params.end || ''}.xlsx`.replace(/\s+/g, ' ').trim());
      setState('idle');
    } catch (error) {
      setState(error?.response?.status === 403 ? 'denied' : 'failed');
    }
  };
  return (
    <div className="assistant-export">
      <button type="button" className="assistant-export-button" onClick={download} disabled={state === 'loading'}>
        {state === 'loading' ? 'Preparing Excel…' : 'Download Excel'}
      </button>
      <span className="assistant-export-note">
        {state === 'denied' ? 'You need Usage & Spend access to download this.'
          : state === 'failed' ? 'The download failed. Please try again.'
            : `${exportParams.label || 'Usage & Spend'} · ${exportParams.start} to ${exportParams.end}`}
      </span>
    </div>
  );
}
