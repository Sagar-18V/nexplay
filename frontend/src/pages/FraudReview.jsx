import { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import api from '../lib/axios'
import { useAuth } from '../context/AuthContext'

// Flags come from FraudRadar (a separate service) after a payment settles. They are advice
// for a human: reviewing records a decision and changes nothing about the payment.
const STATUS_CHIP = {
  OPEN: 'bg-yellow-500/20 text-yellow-300',
  CONFIRMED: 'bg-red-500/20 text-red-300',
  DISMISSED: 'bg-gray-500/20 text-gray-300',
}
const TABS = ['OPEN', 'CONFIRMED', 'DISMISSED']

const money = (n, currency) => `${currency === 'INR' ? '₹' : `${currency} `}${(Number(n) / 100).toLocaleString('en-IN', { minimumFractionDigits: 2 })}`

function ScoreBar({ score }) {
  const pct = Math.round(score * 100)
  const tone = score >= 0.9 ? 'bg-red-500' : score >= 0.7 ? 'bg-orange-400' : 'bg-yellow-400'
  return (
    <div className="flex items-center gap-2" title={`Anomaly score ${score.toFixed(3)}`}>
      <div className="w-20 h-1.5 rounded bg-gray-800 overflow-hidden">
        <div className={`h-full ${tone}`} style={{ width: `${pct}%` }} />
      </div>
      <span className="text-xs text-gray-300 tabular-nums">{score.toFixed(2)}</span>
    </div>
  )
}

export default function FraudReview() {
  const { merchant } = useAuth()
  const isAdmin = merchant?.role === 'ADMIN'
  const [tab, setTab] = useState('OPEN')
  const [flags, setFlags] = useState([])
  const [total, setTotal] = useState(0)
  const [lag, setLag] = useState(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState(null)
  const [busy, setBusy] = useState(null)
  const [reload, setReload] = useState(0)

  useEffect(() => {
    api.get('/fraud/flags', { params: { status: tab, limit: 50 } })
      .then((res) => { setFlags(res.data.data); setTotal(res.data.meta.total); setError(null) })
      .catch((err) => setError(err.response?.data?.message ?? 'Failed to load flags'))
      .finally(() => setLoading(false))
    api.get('/metrics/outbox').then((res) => setLag(res.data.data)).catch(() => setLag(null))
  }, [tab, reload])

  const review = (id, decision) => {
    setBusy(id)
    api.post(`/fraud/flags/${id}/review`, { decision })
      .catch((err) => setError(err.response?.data?.message ?? 'Review failed'))
      .finally(() => { setBusy(null); setReload((n) => n + 1) })
  }

  return (
    <div className="p-8 text-white">
      <div className="flex items-center justify-between mb-2">
        <h1 className="text-2xl font-semibold">Fraud review</h1>
        {lag && (
          <span className="text-xs text-gray-400">
            Event stream {lag.enabled ? 'on' : 'off'}
            {lag.enabled && ` · ${lag.unpublished} waiting to publish${lag.unpublished ? `, oldest ${Math.round(lag.oldestAgeSeconds)} s` : ''}`}
          </span>
        )}
      </div>
      <p className="text-sm text-gray-400 mb-6">
        Anomalies FraudRadar spotted after payments settled. Payments are never blocked or reversed by a flag;
        {isAdmin ? ' confirm or dismiss each one, then refund from the transaction if needed.' : ' an admin reviews each one.'}
      </p>

      <div className="flex gap-2 mb-4">
        {TABS.map((t) => (
          <button key={t} onClick={() => { setLoading(true); setTab(t) }}
            className={`px-3 py-1.5 rounded-lg text-sm ${tab === t ? 'bg-indigo-600' : 'bg-gray-900 text-gray-400 hover:text-white'}`}>
            {t.charAt(0) + t.slice(1).toLowerCase()}{tab === t && !loading ? ` (${total})` : ''}
          </button>
        ))}
      </div>

      {error && <div className="mb-4 px-4 py-2 rounded-lg bg-red-500/10 border border-red-500/30 text-red-300 text-sm">{error}</div>}

      <div className="rounded-xl border border-gray-800 overflow-hidden">
        {loading ? (
          <div className="px-4 py-6 text-gray-500 text-sm">Loading…</div>
        ) : flags.length === 0 ? (
          <div className="px-4 py-6 text-gray-500 text-sm">No {tab.toLowerCase()} flags.</div>
        ) : flags.map((f) => (
          <div key={f.id} className="px-4 py-4 border-t border-gray-800 first:border-t-0">
            <div className="flex items-start justify-between gap-6">
              <div className="min-w-0">
                <div className="flex items-center gap-3 mb-1">
                  <span className={`px-2 py-0.5 rounded-full text-xs font-medium ${STATUS_CHIP[f.status]}`}>{f.status}</span>
                  <ScoreBar score={f.score} />
                  <span className="text-xs text-gray-500">{f.source}</span>
                </div>
                <div className="text-sm">
                  {money(f.transaction.amount, f.transaction.currency)} · {f.transaction.method} via {f.transaction.gateway} ·{' '}
                  <span className={f.transaction.status === 'SUCCESS' ? 'text-green-400' : 'text-red-400'}>{f.transaction.status}</span>
                  {' · '}
                  <Link to={`/transactions/${f.transaction.intentId}`} className="text-indigo-400 hover:underline">view payment</Link>
                </div>
                {f.reasons.length > 0 && (
                  <ul className="mt-1 text-xs text-gray-400 list-disc list-inside">
                    {f.reasons.map((r) => <li key={r}>{r}</li>)}
                  </ul>
                )}
                {f.reviewNote && <p className="mt-1 text-xs text-gray-500">Note: {f.reviewNote}</p>}
              </div>
              <div className="flex flex-col items-end gap-2 shrink-0">
                <span className="text-xs text-gray-500">{new Date(f.createdAt).toLocaleString('en-IN')}</span>
                {isAdmin && f.status === 'OPEN' && (
                  <div className="flex gap-2">
                    <button onClick={() => review(f.id, 'CONFIRMED')} disabled={busy === f.id}
                      className="px-3 py-1 rounded bg-red-600 text-sm disabled:opacity-40">Confirm fraud</button>
                    <button onClick={() => review(f.id, 'DISMISSED')} disabled={busy === f.id}
                      className="px-3 py-1 rounded bg-gray-700 text-sm disabled:opacity-40">Dismiss</button>
                  </div>
                )}
              </div>
            </div>
          </div>
        ))}
      </div>
    </div>
  )
}
