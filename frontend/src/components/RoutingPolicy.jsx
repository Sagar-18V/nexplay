import { useEffect, useState } from 'react'
import api from '../lib/axios'
import ai from '../lib/ai'
import { useAuth } from '../context/AuthContext'

const weightOf = (policy, method, gateway) =>
  policy?.weights?.[method]?.find((w) => w.gateway === gateway)?.weight ?? 0

function WeightsTable({ policy, base }) {
  const methods = Object.keys(policy.weights)
  const gateways = policy.weights[methods[0]].map((w) => w.gateway)
  return (
    <table className="w-full text-sm">
      <thead>
        <tr className="text-gray-400">
          <th className="text-left font-normal py-1">Method</th>
          {gateways.map((g) => <th key={g} className="text-right font-normal py-1">{g}</th>)}
        </tr>
      </thead>
      <tbody>
        {methods.map((m) => (
          <tr key={m} className="border-t border-gray-800">
            <td className="py-1">{m}</td>
            {gateways.map((g) => {
              const w = weightOf(policy, m, g)
              const delta = base ? w - weightOf(base, m, g) : 0
              return (
                <td key={g} className="text-right py-1">
                  {w}
                  {delta !== 0 && (
                    <span className={delta > 0 ? 'text-green-400' : 'text-red-400'}> ({delta > 0 ? '+' : ''}{delta})</span>
                  )}
                </td>
              )
            })}
          </tr>
        ))}
      </tbody>
    </table>
  )
}

export default function RoutingPolicy() {
  const { merchant } = useAuth()
  const isAdmin = merchant?.role === 'ADMIN'
  const [active, setActive] = useState(null)
  const [proposals, setProposals] = useState([])
  const [reload, setReload] = useState(0)
  const [notice, setNotice] = useState(null)
  const [busy, setBusy] = useState(false)

  useEffect(() => {
    api.get('/routing/policy').then((res) => setActive(res.data.data)).catch(() => setActive(null))
    if (isAdmin) {
      api.get('/routing/policies', { params: { status: 'PROPOSED', limit: 10 } })
        .then((res) => setProposals(res.data.data))
        .catch(() => setProposals([]))
    }
  }, [reload, isAdmin])

  const decide = (id, action) => {
    setBusy(true)
    api.post(`/routing/policies/${id}/${action}`, {})
      .then((res) => setNotice(action === 'approve'
        ? `Approved: routing version ${res.data.data.version} is now active.` : 'Proposal rejected.'))
      .catch((err) => setNotice(err.response?.data?.message ?? 'Request failed'))
      .finally(() => { setBusy(false); setReload((n) => n + 1) })
  }

  const askAgent = () => {
    setBusy(true)
    setNotice('The routing agent is analysing the last hour of traffic…')
    ai.post('/v1/agents/routing/runs', { windowMinutes: 60 })
      .then((res) => setNotice(`Routing agent: ${res.data.data.outcome.replaceAll('_', ' ')}. ${res.data.data.detail ?? ''}`))
      .catch((err) => setNotice(err.response?.data?.message ?? 'AI service is not reachable.'))
      .finally(() => { setBusy(false); setReload((n) => n + 1) })
  }

  if (!active) return null
  return (
    <div className="rounded-xl border border-gray-800 p-4 mb-6">
      <div className="flex items-center justify-between mb-3">
        <h2 className="font-medium">Routing policy · version {active.version}</h2>
        {isAdmin && (
          <button onClick={askAgent} disabled={busy}
            className="px-3 py-1.5 rounded-lg bg-indigo-600 text-sm disabled:opacity-40">
            ✦ Ask AI for a proposal
          </button>
        )}
      </div>
      <WeightsTable policy={active} />
      {notice && <p className="mt-3 text-sm text-gray-300">{notice}</p>}

      {isAdmin && proposals.length > 0 && (
        <div className="mt-5 space-y-4">
          <h3 className="text-sm text-gray-400">Waiting for your approval</h3>
          {proposals.map((p) => {
            const stale = p.basedOnVersion !== active.version
            return (
            <div key={p.id} className={`rounded-lg border p-3 ${stale ? 'border-gray-700 opacity-60' : 'border-indigo-500/40'}`}>
              <div className="text-xs text-gray-400 mb-1">
                {p.agentKeyId ? 'Proposed by the routing agent' : 'Proposed by an admin'} against version {p.basedOnVersion}
                {stale && ' · out of date: routing changed since, so it can only be rejected'}
              </div>
              <p className="text-sm mb-2">{p.rationale}</p>
              <WeightsTable policy={p} base={active} />
              <div className="mt-3 flex gap-2">
                {!stale && (
                  <button onClick={() => decide(p.id, 'approve')} disabled={busy}
                    className="px-3 py-1 rounded bg-green-600 text-sm disabled:opacity-40">Approve</button>
                )}
                <button onClick={() => decide(p.id, 'reject')} disabled={busy}
                  className="px-3 py-1 rounded bg-gray-700 text-sm disabled:opacity-40">Reject</button>
              </div>
            </div>
            )
          })}
        </div>
      )}
    </div>
  )
}
