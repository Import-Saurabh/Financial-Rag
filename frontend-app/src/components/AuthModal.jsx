import React, { useState } from 'react';
import { X, ShieldAlert, Eye, EyeOff, Zap } from 'lucide-react';
import { SignIn, SignUp } from '@clerk/react';

function ClerkAuthSection({
  isRegister,
  isClerkSignedIn,
  clerkSyncing,
  onRetryClerkSync,
  onResetClerkSession,
}) {
  if (isClerkSignedIn) {
    return (
      <div className="w-full py-6 px-4 rounded-2xl bg-[#050508] border border-white/10 text-center space-y-3">
        <p className="text-sm font-semibold text-white">
          {clerkSyncing ? 'Signing you in to Terminal...' : 'Clerk session active'}
        </p>
        <p className="text-xs text-gray-300">
          {clerkSyncing
            ? 'Verifying your account with the backend server.'
            : 'Click below to complete sign-in or switch to another account.'}
        </p>
        <div className="flex items-center justify-center gap-2 pt-1">
          <button
            type="button"
            disabled={clerkSyncing}
            onClick={onRetryClerkSync}
            className="px-4 py-2 rounded-xl bg-[#ff6600] hover:bg-[#e65c00] text-white text-xs font-semibold transition-colors disabled:opacity-50"
          >
            {clerkSyncing ? 'Connecting...' : 'Continue to Terminal'}
          </button>
          <button
            type="button"
            disabled={clerkSyncing}
            onClick={onResetClerkSession}
            className="px-4 py-2 rounded-xl bg-white/5 hover:bg-white/10 border border-white/15 text-white text-xs font-medium transition-colors disabled:opacity-50"
          >
            Switch account
          </button>
        </div>
      </div>
    );
  }

  const appearance = {
    variables: {
      colorPrimary: '#ff6600',
      colorBackground: '#0c0d14',
      colorForeground: '#ffffff',
      colorText: '#ffffff',
      colorTextSecondary: '#e5e7eb',
      colorMutedForeground: '#e5e7eb',
      colorTextOnPrimaryBackground: '#ffffff',
      colorPrimaryForeground: '#ffffff',
      colorInputBackground: '#050508',
      colorInput: '#050508',
      colorInputText: '#ffffff',
      colorInputForeground: '#ffffff',
      colorNeutral: '#ffffff',
      colorMuted: '#141622',
      colorBorder: 'rgba(255, 255, 255, 0.16)',
      borderRadius: '0.75rem',
    },
    elements: {
      rootBox: 'w-full finrag-clerk-root',
      cardBox: 'w-full bg-transparent shadow-none',
      card: 'bg-transparent shadow-none border-0 p-0 w-full',
      headerTitle: 'hidden',
      headerSubtitle: 'hidden',
      socialButtonsBlockButton: {
        backgroundColor: 'rgba(255, 255, 255, 0.06)',
        border: '1px solid rgba(255, 255, 255, 0.18)',
        color: '#ffffff',
      },
      socialButtonsBlockButtonText: {
        color: '#ffffff',
      },
      dividerText: {
        color: '#e5e7eb',
      },
      dividerLine: {
        backgroundColor: 'rgba(255, 255, 255, 0.16)',
      },
      formFieldLabel: {
        color: '#ffffff',
      },
      formFieldInput: {
        backgroundColor: '#050508',
        border: '1px solid rgba(255, 255, 255, 0.18)',
        color: '#ffffff',
      },
      formFieldInputShowPasswordButton: {
        color: '#e5e7eb',
      },
      formButtonPrimary: {
        backgroundColor: '#ff6600',
        color: '#ffffff',
        fontWeight: 600,
      },
      footer: {
        background: 'transparent',
      },
      footerActionText: {
        color: '#e5e7eb',
      },
      footerActionLink: {
        color: '#ff6600',
      },
    },
  };

  return (
    <div className="w-full flex justify-center">
      {isRegister ? (
        <SignUp routing="virtual" appearance={appearance} />
      ) : (
        <SignIn routing="virtual" appearance={appearance} />
      )}
    </div>
  );
}

export default function AuthModal({
  isOpen,
  onClose,
  onAuthSuccess,
  isClerkConfigured = false,
  isClerkSignedIn = false,
  clerkSyncing = false,
  clerkSyncError = '',
  onRetryClerkSync = null,
  onResetClerkSession = null,
}) {
  const allowLocalFallback = !isClerkConfigured || import.meta.env.VITE_ALLOW_LOCAL_AUTH === 'true';
  const [useLocalAuth, setUseLocalAuth] = useState(!isClerkConfigured);
  const [isRegister, setIsRegister] = useState(false);
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [name, setName] = useState('');
  const [showPassword, setShowPassword] = useState(false);
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(false);

  if (!isOpen) return null;

  const completeBackendSession = (data) => {
    localStorage.setItem('nifty_auth_token', data.token);
    localStorage.setItem('nifty_user', JSON.stringify(data.user));
    onAuthSuccess(data.user);
    onClose();
  };

  const handleSubmit = async (e) => {
    e.preventDefault();
    setError('');
    setLoading(true);

    const endpoint = isRegister ? '/api/auth/register' : '/api/auth/login';
    const payload = isRegister
      ? { username: username.trim(), password, name: name.trim() }
      : { username: username.trim(), password };

    try {
      const res = await fetch(endpoint, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });

      const data = await res.json();
      if (!res.ok) {
        throw new Error(data.detail || 'Authentication failed. Please check your credentials.');
      }

      completeBackendSession(data);
    } catch (err) {
      setError(err.message);
    } finally {
      setLoading(false);
    }
  };

  const showClerk = isClerkConfigured && !useLocalAuth;

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center p-4 bg-black/80 backdrop-blur-md animate-fade-in">
      <div className="relative w-full max-w-md bg-[#0c0d14] border border-orange-500/20 rounded-3xl p-7 shadow-2xl glow-orange max-h-[92vh] overflow-y-auto">
        <button
          onClick={onClose}
          className="absolute top-5 right-5 p-1.5 rounded-full text-gray-400 hover:text-white hover:bg-white/5 transition-colors"
        >
          <X className="w-4 h-4" />
        </button>

        <div className="text-center mb-5">
          <div className="inline-flex items-center justify-center w-12 h-12 rounded-2xl bg-gradient-to-br from-[#ff6600] to-[#b34700] p-0.5 mb-3 glow-orange-sm shadow-lg">
            <div className="w-full h-full bg-[#050508] rounded-[14px] flex items-center justify-center">
              <Zap className="w-6 h-6 text-[#ff6600]" />
            </div>
          </div>

          <h2 className="text-2xl font-bold text-white tracking-tight">
            {isRegister ? 'Create an account' : 'Welcome back'}
          </h2>
          <p className="text-xs text-gray-400 mt-1">
            {isRegister ? 'Sign up to research Nifty equities' : 'Log in to Nifty Financial Rag'}
          </p>
        </div>

        {(error || clerkSyncError) && (
          <div className="mb-4 p-3 rounded-xl bg-red-500/10 border border-red-500/30 text-red-400 text-xs flex items-center gap-2">
            <ShieldAlert className="w-4 h-4 flex-shrink-0" />
            <span>{error || clerkSyncError}</span>
          </div>
        )}

        {showClerk ? (
          <ClerkAuthSection
            isRegister={isRegister}
            isClerkSignedIn={isClerkSignedIn}
            clerkSyncing={clerkSyncing}
            onRetryClerkSync={onRetryClerkSync}
            onResetClerkSession={onResetClerkSession}
          />
        ) : (
          <form onSubmit={handleSubmit} className="space-y-3.5">
            {isRegister && (
              <div>
                <label className="block text-xs font-medium text-gray-300 mb-1">Full Name</label>
                <input
                  type="text"
                  required
                  value={name}
                  onChange={(e) => setName(e.target.value)}
                  placeholder="Full name"
                  className="w-full px-4 py-2.5 bg-[#050508] border border-white/10 rounded-xl text-sm text-white placeholder-gray-500 focus:outline-none focus:border-[#ff6600] focus:ring-1 focus:ring-[#ff6600] transition-colors"
                />
              </div>
            )}

            <div>
              <label className="block text-xs font-medium text-gray-300 mb-1">Username</label>
              <input
                type="text"
                required
                autoFocus
                value={username}
                onChange={(e) => setUsername(e.target.value)}
                placeholder="Username"
                autoComplete="username"
                className="w-full px-4 py-2.5 bg-[#050508] border border-white/10 rounded-xl text-sm text-white placeholder-gray-500 focus:outline-none focus:border-[#ff6600] focus:ring-1 focus:ring-[#ff6600] transition-colors"
              />
            </div>

            <div>
              <label className="block text-xs font-medium text-gray-300 mb-1">Password</label>
              <div className="relative">
                <input
                  type={showPassword ? 'text' : 'password'}
                  required
                  value={password}
                  onChange={(e) => setPassword(e.target.value)}
                  placeholder="Password"
                  autoComplete={isRegister ? 'new-password' : 'current-password'}
                  className="w-full pl-4 pr-10 py-2.5 bg-[#050508] border border-white/10 rounded-xl text-sm text-white placeholder-gray-500 focus:outline-none focus:border-[#ff6600] focus:ring-1 focus:ring-[#ff6600] transition-colors"
                />
                <button
                  type="button"
                  onClick={() => setShowPassword(!showPassword)}
                  className="absolute right-3 top-3 text-gray-400 hover:text-white"
                >
                  {showPassword ? <EyeOff className="w-4 h-4" /> : <Eye className="w-4 h-4" />}
                </button>
              </div>
            </div>

            <button
              type="submit"
              disabled={loading || !username.trim() || !password}
              className="w-full mt-2 py-3 rounded-xl bg-[#ff6600] hover:bg-[#e65c00] text-white font-semibold text-sm transition-all shadow-lg glow-orange-sm flex items-center justify-center gap-2 disabled:opacity-40 disabled:cursor-not-allowed"
            >
              {loading ? (
                <span className="animate-spin inline-block w-4 h-4 border-2 border-white border-t-transparent rounded-full" />
              ) : (
                'Continue'
              )}
            </button>
          </form>
        )}

        <div className="mt-5 text-center text-xs text-gray-400 space-y-2">
          <div>
            {isRegister ? (
              <span>
                Already have an account?{' '}
                <button
                  type="button"
                  onClick={() => {
                    setIsRegister(false);
                    setError('');
                  }}
                  className="text-[#ff6600] hover:underline font-semibold"
                >
                  Log in
                </button>
              </span>
            ) : (
              <span>
                Don&apos;t have an account?{' '}
                <button
                  type="button"
                  onClick={() => {
                    setIsRegister(true);
                    setError('');
                  }}
                  className="text-[#ff6600] hover:underline font-semibold"
                >
                  Sign up
                </button>
              </span>
            )}
          </div>

          {isClerkConfigured && allowLocalFallback && (
            <div>
              <button
                type="button"
                onClick={() => {
                  setUseLocalAuth(!useLocalAuth);
                  setError('');
                }}
                className="text-[11px] text-gray-500 hover:text-gray-300 underline"
              >
                {useLocalAuth ? 'Use Clerk Sign-In' : 'Use local username login'}
              </button>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
