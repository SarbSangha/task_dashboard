#!/usr/bin/env node
// protocol-replay-engine.js
//
// Standalone, browser-independent replay of a raw-frame archive (exported
// via window.__rmwExportRawFrames() in content-chatgpt-network.js) through
// the exact same frame-dispatch/patch-application logic the live extension
// uses. Reproduces a capture bug deterministically - no browser, no
// ChatGPT, no network, no waiting for a live stream to happen again.
//
// Uses chatgpt-stream-reducer.js - the SAME module the live extension
// loads - so replay can never drift from live capture. (This file used to
// carry a hand-copied duplicate of the old parser, which is how the parser's
// blind spot for ChatGPT's sticky p/o delta frames went unnoticed.)
//
// Usage:
//   node protocol-replay-engine.js <raw-frame-archive.json>
//
// Input shape (one array element per archived frame):
//   { correlationId, frameIndex, arrivalTimestamp, frame: <raw parsed SSE frame> }
//
// Output: prints a per-turn summary to stdout, and writes a full
// <input>.replay-output.json with every reconstructed message and the
// final reply text for every turn found in the archive.

const fs = require('fs');
const path = require('path');
const { createStreamReducer } = require('./chatgpt-stream-reducer.js');

function replayOneTurn(correlationId, entries) {
  entries.sort((a, b) => a.frameIndex - b.frameIndex);
  const reducer = createStreamReducer();
  entries.forEach((entry) => reducer.pushFrame(entry.frame));
  const picked = reducer.pickResponse();
  return {
    correlationId,
    frameCount: entries.length,
    stats: reducer.stats,
    messages: reducer.messages().map((message) => ({
      id: message.id || null,
      role: message.author?.role || null,
      contentType: message.content?.content_type || null,
      channel: message.channel || null,
      hidden: Boolean(message.metadata?.is_visually_hidden_from_conversation),
    })),
    finalMessageId: picked?.id || null,
    finalRole: picked?.message?.author?.role || null,
    finalRecipient: picked?.message?.recipient || null,
    finalTextLength: picked ? picked.displayText.length : 0,
    finalText: picked ? picked.displayText : '',
    rawText: picked ? picked.rawText : '',
  };
}

function replay(archiveEntries) {
  const byCorrelation = new Map();
  for (const entry of archiveEntries) {
    if (!byCorrelation.has(entry.correlationId)) byCorrelation.set(entry.correlationId, []);
    byCorrelation.get(entry.correlationId).push(entry);
  }
  const results = [];
  for (const [correlationId, entries] of byCorrelation) {
    results.push(replayOneTurn(correlationId, entries));
  }
  return results;
}

function main() {
  const inputPath = process.argv[2];
  if (!inputPath) {
    console.error('Usage: node protocol-replay-engine.js <raw-frame-archive.json>');
    process.exit(1);
  }
  const raw = JSON.parse(fs.readFileSync(inputPath, 'utf8'));
  const results = replay(raw);

  for (const result of results) {
    console.log(`\n=== Turn ${result.correlationId} ===`);
    console.log(`Frames: ${result.frameCount}`);
    console.log(`Reducer stats: ${JSON.stringify(result.stats)}`);
    console.log(`Final message id: ${result.finalMessageId} (role=${result.finalRole}, recipient=${result.finalRecipient})`);
    console.log(`Final text length: ${result.finalTextLength}`);
    console.log(`Final text:\n${result.finalText}`);
  }

  const outputPath = path.join(
    path.dirname(inputPath),
    `${path.basename(inputPath, '.json')}.replay-output.json`
  );
  fs.writeFileSync(outputPath, JSON.stringify(results, null, 2));
  console.log(`\nFull replay output (including per-frame mutation log) written to:\n${outputPath}`);
}

if (require.main === module) {
  main();
}

module.exports = { replay, replayOneTurn };
