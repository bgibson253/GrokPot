import { useMemo } from 'react'
import { CHATGPT_PROVIDER, normalizeProviders, signinName, thisMachine } from './ModelPicker'
import type { ModelsResponse } from '../types'

/** Shown until at least one real provider is connected: one click per provider. */
export function ConnectBanner({
  models,
  onConnect,
}: {
  models: ModelsResponse | null
  onConnect: (providerId: string) => void
}) {
  const providers = useMemo(
    () => normalizeProviders(models).filter((p) => p.id !== 'mock' && p.kind !== 'custom'),
    [models],
  )
  // v5.0 (§34.6): "Sign in with ChatGPT" is the first chip when that provider is
  // there — a subscription the user already pays for, and nothing to paste.
  // v3.8 (§30): the built-in engine needs no key and no install, so it comes next.
  const order = [CHATGPT_PROVIDER, 'claude', 'local', 'anthropic', 'openai', 'openrouter', 'vercel', 'gemini', 'groq', 'ollama', 'xai', 'mistral', 'deepseek', 'lmstudio']
  const sorted = [...providers].sort((a, b) => {
    const ia = order.indexOf(a.id)
    const ib = order.indexOf(b.id)
    return (ia === -1 ? 99 : ia) - (ib === -1 ? 99 : ib)
  })
  const machine = thisMachine()
  const hasChatGPT = providers.some((p) => p.connect === 'signin' || p.id === CHATGPT_PROVIDER)

  return (
    <div className="banner banner-connect">
      <div className="banner-connect-text">
        <strong>Connect a model to get started.</strong>{' '}
        <span className="muted">
          {hasChatGPT
            ? 'Already pay for ChatGPT or Claude? Sign in and that subscription becomes your models — no key anywhere. '
            : ''}
          Pick a provider — the key page opens in your browser and the key is saved the moment you
          paste it. OpenRouter is one click, Gemini and Groq have free tiers, and Built-in runs
          models on this {machine} with nothing to install.
        </span>
      </div>
      <div className="chip-row">
        {sorted.map((p) => {
          const builtin = p.connect === 'builtin'
          const label = builtin
            ? `Run models on this ${machine} (free)`
            : // v5.0 (§34.6): the ChatGPT subscription, through OpenAI's Codex.
              p.connect === 'signin'
              ? `Sign in with ${signinName(p)}`
              : p.connect === 'oauth'
                ? `Sign in with ${p.name}`
                : p.connect === 'install'
                  ? p.reachable
                    ? `Add ${p.name.replace(/ \(local\)$/i, '')} model`
                    : `Install ${p.name.replace(/ \(local\)$/i, '')}`
                  : p.name
          return (
            <button key={p.id} className="btn btn-xs btn-connect" onClick={() => onConnect(p.id)}>
              {label}
              {p.free_tier && !builtin ? <span className="tag-free">free</span> : null}
            </button>
          )
        })}
      </div>
    </div>
  )
}
