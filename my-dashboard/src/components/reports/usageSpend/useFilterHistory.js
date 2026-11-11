import { useEffect, useRef, useState } from 'react';

const MAX_STEPS = 30;

/**
 * Step-by-step "Back" for the Usage & Spend filters.
 *
 * Remembers every filter set the page moves away from, so a drill-down
 * (pick a person, then a tool, ...) can be undone one level at a time instead
 * of only all at once with Reset.
 *
 * `snapshot` is the current filter state and `key` a string that changes
 * exactly when the filters do. Each change of `key` is one step: a dropdown,
 * a chart or table drill (several filters at once), the date range, a
 * settled search, or Reset (so Reset can be undone too). `goBack(apply)`
 * passes the previous snapshot to `apply`, which restores it; restoring is not
 * itself recorded as a step.
 */
export default function useFilterHistory(snapshot, key) {
  const [steps, setSteps] = useState([]);
  const current = useRef({ key, snapshot });
  const restoringKey = useRef(null);

  useEffect(() => {
    const before = current.current;
    current.current = { key, snapshot };
    if (before.key === key) return;
    const restored = restoringKey.current === key;
    restoringKey.current = null;
    if (restored) return;
    setSteps((list) => [...list.slice(-(MAX_STEPS - 1)), before]);
    // `snapshot` changes together with `key` by contract.
  }, [key]); // eslint-disable-line react-hooks/exhaustive-deps

  const goBack = (apply) => {
    if (!steps.length) return;
    const last = steps[steps.length - 1];
    restoringKey.current = last.key;
    setSteps(steps.slice(0, -1));
    apply(last.snapshot);
  };

  return {
    canGoBack: steps.length > 0,
    depth: steps.length,
    previous: steps.length ? steps[steps.length - 1].snapshot : null,
    goBack,
  };
}
