import { useState } from 'react'
import { Link, useNavigate } from 'react-router'
import { Eye, EyeOff, Mail, Lock, User, ArrowRight } from 'lucide-react'
import { useAuth } from '@/context/AuthContext'
import { cn } from '@/lib/utils'
import GrottoLogo from '@/components/GrottoLogo'

const STRENGTH_LABELS = ['Weak', 'Fair', 'Good', 'Strong']
const STRENGTH_COLORS = ['bg-danger', 'bg-amber-500', 'bg-green-600', 'bg-accent']
const STRENGTH_TEXT_COLORS = ['text-danger', 'text-amber-500', 'text-green-600', 'text-accent']

function getPasswordStrength(pw: string): number {
  if (pw.length === 0) return 0
  let score = 0
  if (pw.length >= 8) score++
  if (pw.length >= 12) score++
  if (/[A-Z]/.test(pw) && /[0-9]/.test(pw)) score++
  if (/[^A-Za-z0-9]/.test(pw)) score++
  return Math.min(score, 4)
}

export default function Register() {
  const { register } = useAuth()
  const navigate = useNavigate()

  const [username, setUsername] = useState('')
  const [email, setEmail] = useState('')
  const [password, setPassword] = useState('')
  const [showPassword, setShowPassword] = useState(false)
  const [usernameError, setUsernameError] = useState(false)
  const [emailError, setEmailError] = useState(false)
  const [passwordError, setPasswordError] = useState(false)
  const [usernameShake, setUsernameShake] = useState(false)
  const [emailShake, setEmailShake] = useState(false)
  const [passwordShake, setPasswordShake] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [loading, setLoading] = useState(false)

  const strength = getPasswordStrength(password)

  function shake(setter: (v: boolean) => void) {
    setter(true)
    setTimeout(() => setter(false), 300)
  }

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault()
    const emailRe = /^[^\s@]+@[^\s@]+\.[^\s@]+$/
    let valid = true

    if (!username.trim()) {
      setUsernameError(true)
      shake(setUsernameShake)
      valid = false
    } else {
      setUsernameError(false)
    }

    if (!emailRe.test(email.trim())) {
      setEmailError(true)
      shake(setEmailShake)
      valid = false
    } else {
      setEmailError(false)
    }

    if (password.length < 8) {
      setPasswordError(true)
      shake(setPasswordShake)
      valid = false
    } else {
      setPasswordError(false)
    }

    if (!valid) return

    setError(null)
    setLoading(true)
    try {
      await register(email, username, password)
      navigate('/', { replace: true })
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Registration failed')
    } finally {
      setLoading(false)
    }
  }

  return (
    <div className="min-h-screen bg-bg text-fg flex items-center justify-center px-4 py-8">
      <div className="w-full max-w-md text-left">
        <div className="flex items-center justify-center gap-2 mb-8 text-accent">
          <GrottoLogo className="size-8" />
          <h1 className="font-display text-2xl font-bold tracking-[0.08em]">GROTTO</h1>
        </div>

        <div className="bg-surface border border-line rounded-xl p-8">
          <h2 className="text-2xl font-bold mb-2 text-center">Join Grotto</h2>
          <p className="text-muted text-sm mb-6 text-center">
            Create an account to start building your library
          </p>

          {error && (
            <div className="bg-danger/10 border border-danger/30 rounded-lg p-3 mb-6">
              <p className="text-danger text-sm">{error}</p>
            </div>
          )}

          <form onSubmit={handleSubmit} noValidate className="space-y-4">
            <div>
              <label className="block text-sm font-medium mb-2">Username</label>
              <div className="relative">
                <User className="absolute left-3 top-1/2 -translate-y-1/2 w-5 h-5 text-muted" />
                <input
                  type="text"
                  value={username}
                  onChange={(e) => setUsername(e.target.value)}
                  autoComplete="username"
                  placeholder="your_username"
                  className={cn(
                    'w-full pl-10 pr-4 py-2.5 bg-card border border-line rounded-lg placeholder:text-faint focus:outline-none focus:ring-2 focus:ring-accent/50 transition-all',
                    usernameError && 'border-danger',
                    usernameShake && 'animate-shake',
                  )}
                />
              </div>
              {usernameError && <p className="text-xs text-danger mt-1.5">Required.</p>}
            </div>

            <div>
              <label className="block text-sm font-medium mb-2">Email address</label>
              <div className="relative">
                <Mail className="absolute left-3 top-1/2 -translate-y-1/2 w-5 h-5 text-muted" />
                <input
                  type="email"
                  value={email}
                  onChange={(e) => setEmail(e.target.value)}
                  autoComplete="email"
                  placeholder="you@example.com"
                  className={cn(
                    'w-full pl-10 pr-4 py-2.5 bg-card border border-line rounded-lg placeholder:text-faint focus:outline-none focus:ring-2 focus:ring-accent/50 transition-all',
                    emailError && 'border-danger',
                    emailShake && 'animate-shake',
                  )}
                />
              </div>
              {emailError && (
                <p className="text-xs text-danger mt-1.5">Please enter a valid email address.</p>
              )}
            </div>

            <div>
              <label className="block text-sm font-medium mb-2">Password</label>
              <div className="relative">
                <Lock className="absolute left-3 top-1/2 -translate-y-1/2 w-5 h-5 text-muted" />
                <input
                  type={showPassword ? 'text' : 'password'}
                  value={password}
                  onChange={(e) => setPassword(e.target.value)}
                  autoComplete="new-password"
                  placeholder="••••••••"
                  className={cn(
                    'w-full pl-10 pr-10 py-2.5 bg-card border border-line rounded-lg placeholder:text-faint focus:outline-none focus:ring-2 focus:ring-accent/50 transition-all',
                    passwordError && 'border-danger',
                    passwordShake && 'animate-shake',
                  )}
                />
                <button
                  type="button"
                  onClick={() => setShowPassword((v) => !v)}
                  className="absolute right-3 top-1/2 -translate-y-1/2 text-muted hover:text-fg transition-colors"
                >
                  {showPassword ? <EyeOff className="w-5 h-5" /> : <Eye className="w-5 h-5" />}
                </button>
              </div>

              <div className="flex gap-1 mt-2">
                {[0, 1, 2, 3].map((i) => (
                  <div
                    key={i}
                    className={cn(
                      'flex-1 h-[3px] rounded-full bg-line transition-colors',
                      password.length > 0 && i < strength && STRENGTH_COLORS[strength - 1],
                    )}
                  />
                ))}
              </div>
              {password.length > 0 && (
                <p className={cn('text-xs mt-1.5', STRENGTH_TEXT_COLORS[strength - 1])}>
                  {STRENGTH_LABELS[strength - 1]}
                </p>
              )}
              {passwordError && (
                <p className="text-xs text-danger mt-1.5">Password must be at least 8 characters.</p>
              )}
            </div>

            <button
              type="submit"
              disabled={loading}
              className="w-full mt-2 bg-accent hover:bg-accent-hover text-on-accent font-semibold py-2.5 rounded-lg transition-all disabled:opacity-50 disabled:cursor-not-allowed flex items-center justify-center gap-2"
            >
              {loading ? 'Creating account…' : 'Create account'}
              {!loading && <ArrowRight className="w-4 h-4" />}
            </button>
          </form>

          <div className="flex items-center gap-3 my-6">
            <div className="flex-1 h-px bg-line" />
            <span className="text-xs text-muted">OR</span>
            <div className="flex-1 h-px bg-line" />
          </div>

          <p className="text-sm text-center text-muted">
            Already have an account?{' '}
            <Link to="/login" className="text-accent hover:text-accent-hover font-semibold transition-colors">
              Sign in
            </Link>
          </p>
        </div>
      </div>
    </div>
  )
}
