import { useState } from 'react'
import ai from '../lib/ai'

const SUGGESTIONS = [
  'Why are my payments failing lately?',
  'What does upi_timeout mean?',
  'What are the current routing weights?',
  'How do I verify a webhook signature?',
]

function Sources({ sources, toolCalls }) {
  if (!sources?.length && !toolCalls?.length) return null
  return (
    <div className="mt-2 flex flex-wrap gap-1.5">
      {toolCalls?.map((t, i) => (
        <span key={`t${i}`} title={t.error ?? JSON.stringify(t.args)}
          className={`px-2 py-0.5 rounded-full text-xs ${t.ok ? 'bg-indigo-500/20 text-indigo-300' : 'bg-red-500/20 text-red-300'}`}>
          ⚙ {t.tool}{t.cached ? ' · cached' : ''}
        </span>
      ))}
      {sources?.filter((s) => s.type === 'doc').map((s) => (
        <span key={s.id} className="px-2 py-0.5 rounded-full text-xs bg-gray-700/60 text-gray-300">📄 {s.title}</span>
      ))}
    </div>
  )
}

export default function Copilot() {
  const [messages, setMessages] = useState([])
  const [question, setQuestion] = useState('')
  const [busy, setBusy] = useState(false)

  const ask = (text) => {
    const q = text.trim()
    if (!q || busy) return
    const history = messages.slice(-6).map(({ role, content }) => ({ role, content }))
    setMessages((m) => [...m, { role: 'user', content: q }])
    setQuestion('')
    setBusy(true)
    ai.post('/v1/copilot/ask', { question: q, history })
      .then((res) => {
        const d = res.data.data
        setMessages((m) => [...m, {
          role: 'assistant', content: d.answer ?? d.error ?? 'No answer.', error: !d.answer,
          sources: d.sources, toolCalls: d.toolCalls, ms: d.durationMs,
        }])
      })
      .catch((err) => {
        const msg = err.response?.data?.message
          ?? (err.response ? `AI service error ${err.response.status}` : 'AI service is not reachable. Start it with docker compose --profile ai up -d.')
        setMessages((m) => [...m, { role: 'assistant', content: msg, error: true }])
      })
      .finally(() => setBusy(false))
  }

  return (
    <div className="p-8 text-white max-w-3xl">
      <h1 className="text-2xl font-semibold mb-2">AI Copilot</h1>
      <p className="text-sm text-gray-400 mb-6">
        Ask about your payments, decline codes and NexPay features. It reads your account with your own
        permissions and the NexPay runbooks, and it can't change anything.
      </p>

      <div className="space-y-4 mb-6">
        {messages.length === 0 && (
          <div className="flex flex-wrap gap-2">
            {SUGGESTIONS.map((s) => (
              <button key={s} onClick={() => ask(s)}
                className="px-3 py-1.5 rounded-full border border-gray-700 text-sm text-gray-300 hover:border-indigo-500">
                {s}
              </button>
            ))}
          </div>
        )}
        {messages.map((m, i) => (
          <div key={i} className={m.role === 'user' ? 'text-right' : ''}>
            <div className={`inline-block text-left rounded-xl px-4 py-3 text-sm max-w-full whitespace-pre-wrap ${
              m.role === 'user' ? 'bg-indigo-600/30' : m.error ? 'bg-red-500/10 text-red-200' : 'bg-gray-800'}`}>
              {m.content}
              {m.role === 'assistant' && <Sources sources={m.sources} toolCalls={m.toolCalls} />}
              {m.ms != null && <div className="mt-1 text-xs text-gray-500">{(m.ms / 1000).toFixed(1)}s</div>}
            </div>
          </div>
        ))}
        {busy && <div className="text-sm text-gray-400">Thinking…</div>}
      </div>

      <form onSubmit={(e) => { e.preventDefault(); ask(question) }} className="flex gap-2">
        <input value={question} onChange={(e) => setQuestion(e.target.value)} maxLength={1000}
          placeholder="e.g. Why did payment 8f1c… fail?"
          className="flex-1 rounded-lg bg-gray-900 border border-gray-700 px-3 py-2 text-sm focus:outline-none focus:border-indigo-500" />
        <button type="submit" disabled={busy || !question.trim()}
          className="px-4 py-2 rounded-lg bg-indigo-600 text-sm font-medium disabled:opacity-40">
          Ask
        </button>
      </form>
    </div>
  )
}
