import { useCallback, useEffect, useState } from 'react';

/**
 * How tool plan fees count in "Total spent" (backend: credit_report costing.py, feeMode):
 *   paid    a plan counts in full in the period that holds its payment day
 *           (purchase date, then each renewal) - money actually paid out;
 *   spread  each plan is spread evenly over its own length (a yearly plan
 *           counts 1/12 a month), pro-rated to the period by days.
 * One choice per browser, shared by Home and Usage & Spend.
 */

const STORAGE_KEY = 'rmw.report.feeMode';
const CHANGE_EVENT = 'rmw-fee-mode-change';
export const DEFAULT_FEE_MODE = 'paid';

export const FEE_MODES = [
  {
    key: 'paid',
    label: 'Paid in period',
    short: 'paid in the period',
    hint: 'A plan counts in full on the day it was bought or renewed. Total spent = what was actually paid in these dates.',
  },
  {
    key: 'spread',
    label: 'Spread monthly',
    short: 'spread over each plan',
    hint: 'Each plan is spread evenly over its length: a yearly plan counts 1/12 a month, a quarterly one 1/3.',
  },
];

const valid = (value) => (FEE_MODES.some((m) => m.key === value) ? value : DEFAULT_FEE_MODE);

function readStored() {
  try {
    return valid(window.localStorage.getItem(STORAGE_KEY));
  } catch {
    return DEFAULT_FEE_MODE;
  }
}

export function feeModeInfo(mode) {
  return FEE_MODES.find((m) => m.key === mode) || FEE_MODES[0];
}

export function useFeeMode() {
  const [mode, setMode] = useState(readStored);

  useEffect(() => {
    const sync = () => setMode(readStored());
    window.addEventListener(CHANGE_EVENT, sync);
    window.addEventListener('storage', sync);        // another tab changed it
    return () => {
      window.removeEventListener(CHANGE_EVENT, sync);
      window.removeEventListener('storage', sync);
    };
  }, []);

  const change = useCallback((next) => {
    const value = valid(next);
    try {
      window.localStorage.setItem(STORAGE_KEY, value);
    } catch {
      // storage blocked: the choice lasts for this page only
    }
    setMode(value);
    window.dispatchEvent(new Event(CHANGE_EVENT));
  }, []);

  return [mode, change];
}
