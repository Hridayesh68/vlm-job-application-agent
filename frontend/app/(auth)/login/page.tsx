'use client'
import { useState } from 'react'
import { useRouter } from 'next/navigation'
import { useAuth } from '@/lib/auth'
import api from '@/lib/api'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Loader2, ArrowRight, Lock } from 'lucide-react'

export default function LoginPage() {
  const [password, setPassword] = useState('')
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(false)
  const router = useRouter()
  const { setAuth } = useAuth()

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault()
    setError('')
    setLoading(true)

    try {
      // Using a default email since we want to remove the email input
      const { data } = await api.post('/auth/login', { email: 'hridayeshdebsarma660@gmail.com', password })
      const meRes = await api.get('/auth/me', {
        headers: { Authorization: `Bearer ${data.access_token}` },
      })
      setAuth(data.access_token, data.refresh_token, meRes.data)
      router.replace('/dashboard')
    } catch (err: any) {
      setError('Invalid password. Please try again.')
    } finally {
      setLoading(false)
    }
  }

  return (
    <div className="min-h-screen flex items-center justify-center" style={{ background: 'hsl(var(--color-surface))' }}>
      <div className="w-full max-w-sm px-6">
        <div className="text-center mb-8">
          <div className="h-12 w-12 mx-auto rounded-xl bg-gradient-to-br from-[hsl(var(--color-accent))] to-[hsl(var(--color-brand))] flex items-center justify-center mb-4">
            <Lock className="h-6 w-6 text-white" />
          </div>
          <h2 className="font-display text-2xl font-bold">Unlock JobAgent</h2>
          <p className="text-muted-foreground">Enter your password to continue.</p>
        </div>

        <form onSubmit={handleSubmit} className="space-y-4">
          {error && (
            <div className="px-4 py-3 rounded-lg text-sm font-medium bg-[hsl(var(--color-error-light))] text-[hsl(var(--color-error))]">
              {error}
            </div>
          )}

          <div className="space-y-2">
            <Input
              type="password"
              placeholder="Enter password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              required
              className="h-11 px-4 bg-white dark:bg-[hsl(234,28%,14%)]"
            />
          </div>

          <Button
            type="submit"
            disabled={loading}
            className="w-full h-11 font-semibold text-white"
            style={{ background: 'linear-gradient(135deg, hsl(var(--color-accent)), hsl(var(--color-accent-hover)))' }}
          >
            {loading ? <Loader2 className="h-4 w-4 animate-spin" /> : <>Unlock <ArrowRight className="h-4 w-4 ml-2" /></>}
          </Button>
        </form>
      </div>
    </div>
  )
}
