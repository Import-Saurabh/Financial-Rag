import React, { useCallback, useEffect, useRef, useState } from 'react';
import Sidebar from './components/Sidebar';
import ChatView from './components/ChatView';
import AdminDashboard from './components/AdminDashboard';
import AuthModal from './components/AuthModal';
import SourceDrawer from './components/SourceDrawer';
import WatchlistModal from './components/WatchlistModal';

const STORAGE_USER_KEY = 'nifty_user';
const STORAGE_TOKEN_KEY = 'nifty_auth_token';

// Helper to get user-scoped chat storage key
const getChatStorageKey = (user) => {
  const username = user?.username ? user.username.toLowerCase().trim() : 'guest';
  return `nifty_rag_chats_v2_${username}`;
};

export default function App({ isClerkConfigured = false, onClerkSignOut = null, clerkAuth = null }) {
  const [currentUser, setCurrentUser] = useState(null);
  const [activeView, setActiveView] = useState('chat'); // 'chat' or 'admin'
  const [sidebarOpen, setSidebarOpen] = useState(true);
  const [isAuthOpen, setIsAuthOpen] = useState(false);
  const [authSyncError, setAuthSyncError] = useState('');
  const [authSyncing, setAuthSyncing] = useState(false);
  const [isWatchlistOpen, setIsWatchlistOpen] = useState(false);
  const [selectedProvider, setSelectedProvider] = useState('auto');
  const [selectedSource, setSelectedSource] = useState(null);
  const [isDrawerOpen, setIsDrawerOpen] = useState(false);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(null);
  const clerkExchangeInFlightRef = useRef(false);
  const clerkExchangeFailedRef = useRef(false);
  const signingOutRef = useRef(false);

  // Chat sessions state
  const [chats, setChats] = useState([]);
  const [activeChatId, setActiveChatId] = useState(null);

  // Load chats for a specific user (from server and scoped localStorage)
  const loadUserChats = async (user) => {
    const storageKey = getChatStorageKey(user);
    let loadedChats = [];

    // 1. Try local storage first for instant render
    const local = localStorage.getItem(storageKey);
    if (local) {
      try {
        const parsed = JSON.parse(local);
        if (Array.isArray(parsed) && parsed.length > 0) {
          loadedChats = parsed;
        }
      } catch (e) {
        console.error('Failed to parse local chats:', e);
      }
    }

    // 2. If user is logged in, sync with server
    const token = localStorage.getItem(STORAGE_TOKEN_KEY);
    if (user && token) {
      try {
        const res = await fetch('/api/user/chats', {
          headers: { 'Authorization': `Bearer ${token}` }
        });
        if (res.ok) {
          const data = await res.json();
          if (Array.isArray(data.chats) && data.chats.length > 0) {
            loadedChats = data.chats;
            localStorage.setItem(storageKey, JSON.stringify(data.chats));
          }
        }
      } catch (err) {
        console.warn('Could not sync chats from server:', err);
      }
    }

    // 3. Fallback to default fresh chat if empty
    if (loadedChats.length === 0) {
      const defaultChat = {
        id: 'chat_' + Date.now(),
        title: 'New chat',
        messages: [],
        createdAt: Date.now()
      };
      loadedChats = [defaultChat];
      localStorage.setItem(storageKey, JSON.stringify(loadedChats));
    }

    setChats(loadedChats);
    setActiveChatId(loadedChats[0].id);
  };

  // Initialize user and their chats on mount, and validate cached token
  useEffect(() => {
    const savedUserStr = localStorage.getItem(STORAGE_USER_KEY);
    const token = localStorage.getItem(STORAGE_TOKEN_KEY);
    let initialUser = null;

    if (savedUserStr && token) {
      try {
        initialUser = JSON.parse(savedUserStr);
        setCurrentUser(initialUser);
      } catch {
        localStorage.removeItem(STORAGE_USER_KEY);
        localStorage.removeItem(STORAGE_TOKEN_KEY);
      }
    }

    loadUserChats(initialUser);

    if (token) {
      fetch('/api/auth/me', {
        headers: { 'Authorization': `Bearer ${token}` },
      })
        .then(async (res) => {
          if (res.status === 401) {
            localStorage.removeItem(STORAGE_USER_KEY);
            localStorage.removeItem(STORAGE_TOKEN_KEY);
            setCurrentUser(null);
            setActiveView('chat');
            return;
          }
          if (res.ok) {
            const data = await res.json().catch(() => null);
            if (data?.user) {
              localStorage.setItem(STORAGE_USER_KEY, JSON.stringify(data.user));
              setCurrentUser(data.user);
            }
          }
        })
        .catch(() => {});
    }
  }, []);

  // Save chats locally (and optionally push full list for new/delete compatibility)
  const saveChats = (newChats, syncFullServer = true) => {
    setChats(newChats);
    const storageKey = getChatStorageKey(currentUser);
    try {
      localStorage.setItem(storageKey, JSON.stringify(newChats));
    } catch (e) {
      console.error('Failed to save chats to storage:', e);
    }

    const token = localStorage.getItem(STORAGE_TOKEN_KEY);
    if (syncFullServer && currentUser && token) {
      fetch('/api/user/chats', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'Authorization': `Bearer ${token}`
        },
        body: JSON.stringify({ chats: newChats })
      }).catch(err => console.warn('Server chat sync failed:', err));
    }
  };

  // Incrementally append finalized message turn(s) to the backend without re-uploading full history
  const persistChatTurnIncremental = (chatId, title, newTurnMessages) => {
    const token = localStorage.getItem(STORAGE_TOKEN_KEY);
    if (!currentUser || !token) return;
    fetch(`/api/user/chats/${chatId}/messages`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'Authorization': `Bearer ${token}`
      },
      body: JSON.stringify({
        title,
        provider_pref: selectedProvider || 'auto',
        messages: newTurnMessages
      })
    }).catch(err => console.warn('Incremental chat turn save failed:', err));
  };

  const activeChat = chats.find(c => c.id === activeChatId) || chats[0] || { messages: [] };

  const handleNewChat = () => {
    const newChat = {
      id: 'chat_' + Date.now(),
      title: 'New chat',
      messages: [],
      createdAt: Date.now()
    };
    const updated = [newChat, ...chats];
    saveChats(updated);
    setActiveChatId(newChat.id);
    setActiveView('chat');
  };

  const handleSelectChat = (chatId) => {
    setActiveChatId(chatId);
    setActiveView('chat');
  };

  const handleDeleteChat = (chatId) => {
    const remaining = chats.filter(c => c.id !== chatId);
    if (remaining.length === 0) {
      const freshChat = {
        id: 'chat_' + Date.now(),
        title: 'New chat',
        messages: [],
        createdAt: Date.now()
      };
      saveChats([freshChat]);
      setActiveChatId(freshChat.id);
    } else {
      saveChats(remaining);
      if (activeChatId === chatId) {
        setActiveChatId(remaining[0].id);
      }
    }

    // Also delete on server
    const token = localStorage.getItem(STORAGE_TOKEN_KEY);
    if (currentUser && token) {
      fetch(`/api/user/chats/${chatId}`, {
        method: 'DELETE',
        headers: { 'Authorization': `Bearer ${token}` }
      }).catch(e => console.warn('Delete chat failed on server:', e));
    }
  };

  const handleRenameChat = (chatId, newTitle) => {
    const updated = chats.map(c => 
      c.id === chatId ? { ...c, title: newTitle } : c
    );
    saveChats(updated, false);
    const token = localStorage.getItem(STORAGE_TOKEN_KEY);
    if (currentUser && token) {
      fetch(`/api/user/chats/${chatId}`, {
        method: 'PATCH',
        headers: {
          'Content-Type': 'application/json',
          'Authorization': `Bearer ${token}`
        },
        body: JSON.stringify({ title: newTitle })
      }).catch(err => console.warn('Rename chat failed on server:', err));
    }
  };

  const handleSendMessage = async (queryText) => {
    if (!queryText.trim() || loading) return;

    const userMsg = {
      id: Date.now().toString(),
      role: 'user',
      content: queryText.trim(),
    };

    const currentMessages = activeChat.messages || [];
    let updatedTitle = activeChat.title;
    if (currentMessages.length === 0 || activeChat.title === 'New chat') {
      updatedTitle = queryText.length > 30 ? queryText.slice(0, 30) + '...' : queryText;
    }

    const assistantId = (Date.now() + 1).toString();
    const initialAssistantMsg = {
      id: assistantId,
      role: 'assistant',
      content: '',
      model_used: 'Connecting stream...',
      latency_sec: 0,
      chunks_used: 0,
      sql_rows: 0,
      sources: [],
      charts: [],
      isStreaming: true,
    };

    const streamingMessages = [...currentMessages, userMsg, initialAssistantMsg];

    const updateActiveChatMessages = (msgs, persistTurn = null) => {
      setChats((prev) => {
        const next = prev.map((c) =>
          c.id === activeChatId
            ? { ...c, title: updatedTitle, messages: msgs, updatedAt: Date.now() }
            : c
        );
        if (persistTurn) {
          try {
            localStorage.setItem(getChatStorageKey(currentUser), JSON.stringify(next));
          } catch (e) {
            console.error('Failed to save chats to storage:', e);
          }
        }
        return next;
      });
      if (Array.isArray(persistTurn) && persistTurn.length > 0) {
        persistChatTurnIncremental(activeChatId, updatedTitle, persistTurn);
      }
    };

    updateActiveChatMessages(streamingMessages, null);
    setLoading(true);
    setError(null);

    try {
      const token = localStorage.getItem(STORAGE_TOKEN_KEY);
      const headers = { 'Content-Type': 'application/json' };
      if (token) {
        headers['Authorization'] = `Bearer ${token}`;
      }

      const response = await fetch('/query/stream', {
        method: 'POST',
        headers,
        body: JSON.stringify({
          query: queryText.trim(),
          provider: selectedProvider || 'auto',
          doc_type: 'both',
        }),
      });

      if (response.status === 401) {
        setIsAuthOpen(true);
        throw new Error('Please sign in to run research queries.');
      }

      if (!response.ok || !response.body) {
        const errData = await response.json().catch(() => ({}));
        throw new Error(errData.detail || `Server returned ${response.status}`);
      }

      const reader = response.body.getReader();
      const decoder = new TextDecoder('utf-8');
      let buffer = '';
      let liveMsg = { ...initialAssistantMsg };

      const processSseFrame = (frameText) => {
        let eventName = 'message';
        const dataLines = [];
        for (const line of frameText.split(/\r?\n/)) {
          if (line.startsWith('event:')) {
            eventName = line.slice(6).trim();
          } else if (line.startsWith('data:')) {
            dataLines.push(line.slice(5).trim());
          }
        }
        if (dataLines.length === 0) return;

        let payload;
        try {
          payload = JSON.parse(dataLines.join('\n'));
        } catch {
          return;
        }

        if (eventName === 'metadata') {
          liveMsg = {
            ...liveMsg,
            sources: payload.sources || [],
            chunks_used: payload.chunks_used || 0,
            sql_rows: payload.sql_rows || 0,
            model_used: payload.pipeline_mode || 'Parallel RAG (Streaming...)',
          };
          updateActiveChatMessages([...currentMessages, userMsg, liveMsg], null);
        } else if (eventName === 'token') {
          liveMsg = {
            ...liveMsg,
            content: liveMsg.content + (payload.delta || ''),
            model_used: payload.model_used || liveMsg.model_used,
          };
          updateActiveChatMessages([...currentMessages, userMsg, liveMsg], null);
        } else if (eventName === 'done') {
          liveMsg = {
            ...liveMsg,
            content: payload.answer || liveMsg.content || 'No response returned from the synthesis pipeline.',
            model_used: payload.model_used || liveMsg.model_used,
            latency_sec: payload.latency_sec || 0,
            chunks_used: payload.chunks_used ?? liveMsg.chunks_used,
            sql_rows: payload.sql_rows ?? liveMsg.sql_rows,
            sources: payload.sources || liveMsg.sources,
            charts: payload.charts || [],
            isStreaming: false,
          };
          updateActiveChatMessages([...currentMessages, userMsg, liveMsg], [userMsg, liveMsg]);
        } else if (eventName === 'error') {
          throw new Error(payload.detail || 'Streaming synthesis error');
        }
      };

      while (true) {
        const { value, done } = await reader.read();
        if (value) {
          buffer += decoder.decode(value, { stream: true });
          const frames = buffer.split(/\r?\n\r?\n/);
          buffer = frames.pop() || '';
          for (const frame of frames) {
            if (frame.trim()) processSseFrame(frame);
          }
        }
        if (done) break;
      }

      if (buffer.trim()) {
        processSseFrame(buffer);
      }

      if (liveMsg.isStreaming) {
        liveMsg = { ...liveMsg, isStreaming: false };
        updateActiveChatMessages([...currentMessages, userMsg, liveMsg], [userMsg, liveMsg]);
      }
    } catch (err) {
      setError(err.message);
      updateActiveChatMessages([...currentMessages, userMsg], [userMsg]);
    } finally {
      setLoading(false);
    }
  };

  const handleAuthSuccess = useCallback((user) => {
    setCurrentUser(user);
    loadUserChats(user); // Load this specific user's chat history
    if (user.role === 'admin') {
      setActiveView('admin');
    } else {
      setActiveView('chat');
    }
  }, []);

  const syncClerkSession = useCallback(async (forceRetry = false) => {
    if (!clerkAuth?.isLoaded || !clerkAuth?.isSignedIn || signingOutRef.current) return;
    if (clerkExchangeInFlightRef.current) return;
    if (!forceRetry && clerkExchangeFailedRef.current) return;

    clerkExchangeInFlightRef.current = true;
    clerkExchangeFailedRef.current = false;
    setAuthSyncing(true);
    setAuthSyncError('');

    try {
      const clerkToken = await clerkAuth.getToken();
      if (!clerkToken) {
        throw new Error('Could not retrieve Clerk session token.');
      }
      const res = await fetch('/api/auth/clerk', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ token: clerkToken }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(data.detail || `Backend rejected Clerk session (${res.status}).`);
      }
      localStorage.setItem(STORAGE_TOKEN_KEY, data.token);
      localStorage.setItem(STORAGE_USER_KEY, JSON.stringify(data.user));
      handleAuthSuccess(data.user);
      setIsAuthOpen(false);
    } catch (err) {
      clerkExchangeFailedRef.current = true;
      setAuthSyncError(err.message || 'Clerk authentication failed.');
    } finally {
      clerkExchangeInFlightRef.current = false;
      setAuthSyncing(false);
    }
  }, [clerkAuth, handleAuthSuccess]);

  // Automatically exchange Clerk session (including after OAuth redirect back to the app)
  useEffect(() => {
    if (!clerkAuth?.isLoaded) return;
    if (!clerkAuth.isSignedIn) {
      clerkExchangeFailedRef.current = false;
      setAuthSyncError('');
      return;
    }
    const existingToken = localStorage.getItem(STORAGE_TOKEN_KEY);
    if (!currentUser || !existingToken) {
      syncClerkSession(false);
    }
  }, [clerkAuth?.isLoaded, clerkAuth?.isSignedIn, currentUser, syncClerkSession]);

  const handleResetClerkSession = useCallback(async () => {
    clerkExchangeFailedRef.current = false;
    setAuthSyncError('');
    signingOutRef.current = true;
    try {
      if (clerkAuth?.signOut) {
        await clerkAuth.signOut();
      } else if (onClerkSignOut) {
        await Promise.resolve(onClerkSignOut());
      }
    } catch {
      // Ignore sign-out errors and allow fresh login
    } finally {
      signingOutRef.current = false;
    }
  }, [clerkAuth, onClerkSignOut]);

  const handleLogout = async () => {
    signingOutRef.current = true;
    clerkExchangeFailedRef.current = false;
    setAuthSyncError('');
    const token = localStorage.getItem(STORAGE_TOKEN_KEY);
    if (token) {
      fetch('/api/auth/logout', {
        method: 'POST',
        headers: { 'Authorization': `Bearer ${token}` }
      }).catch(() => {});
    }
    localStorage.removeItem(STORAGE_TOKEN_KEY);
    localStorage.removeItem(STORAGE_USER_KEY);
    setCurrentUser(null);
    setActiveView('chat');
    loadUserChats(null); // Switch to clean guest chats
    try {
      if (clerkAuth?.signOut) {
        await clerkAuth.signOut();
      } else if (onClerkSignOut) {
        await Promise.resolve(onClerkSignOut());
      }
    } catch {
      // Ignore Clerk signOut errors
    } finally {
      signingOutRef.current = false;
    }
  };

  const handleSelectSource = (src) => {
    setSelectedSource(src);
    setIsDrawerOpen(true);
  };

  const handleQueryStock = (symbol, query) => {
    handleNewChat();
    setTimeout(() => {
      handleSendMessage(query);
    }, 150);
  };

  return (
    <div className="flex h-screen w-screen overflow-hidden bg-[#050508] text-gray-100 font-sans selection:bg-[#ff6600] selection:text-white">
      
      {/* ChatGPT-style Collapsible Left Sidebar */}
      <Sidebar
        isOpen={sidebarOpen}
        onToggle={() => setSidebarOpen(!sidebarOpen)}
        chats={chats}
        activeChatId={activeChatId}
        onSelectChat={handleSelectChat}
        onNewChat={handleNewChat}
        onDeleteChat={handleDeleteChat}
        onRenameChat={handleRenameChat}
        currentUser={currentUser}
        activeView={activeView}
        setActiveView={setActiveView}
        onOpenAuth={() => setIsAuthOpen(true)}
        onLogout={handleLogout}
        onOpenWatchlist={() => setIsWatchlistOpen(true)}
      />

      {/* Main Content Area */}
      <div className="flex-1 flex flex-col h-full overflow-hidden">
        {activeView === 'admin' && currentUser?.role === 'admin' ? (
          <div className="flex-1 overflow-y-auto">
            <AdminDashboard currentUser={currentUser} />
          </div>
        ) : (
          <ChatView
            messages={activeChat.messages || []}
            onSendMessage={handleSendMessage}
            loading={loading}
            error={error}
            onSelectSource={handleSelectSource}
            selectedProvider={selectedProvider}
            setSelectedProvider={setSelectedProvider}
            onToggleSidebar={() => setSidebarOpen(!sidebarOpen)}
            onNewChat={handleNewChat}
            onOpenWatchlist={() => setIsWatchlistOpen(true)}
          />
        )}
      </div>

      {/* ChatGPT-style Clean Authentication Modal */}
      <AuthModal
        isOpen={isAuthOpen}
        onClose={() => setIsAuthOpen(false)}
        onAuthSuccess={handleAuthSuccess}
        isClerkConfigured={isClerkConfigured}
        isClerkSignedIn={Boolean(clerkAuth?.isSignedIn)}
        clerkSyncing={authSyncing}
        clerkSyncError={authSyncError}
        onRetryClerkSync={() => syncClerkSession(true)}
        onResetClerkSession={handleResetClerkSession}
      />

      {/* Personal Corporate Concall & Filing Watchlist Modal */}
      <WatchlistModal
        isOpen={isWatchlistOpen}
        onClose={() => setIsWatchlistOpen(false)}
        currentUser={currentUser}
        onQueryStock={handleQueryStock}
        onOpenAuth={() => {
          setIsWatchlistOpen(false);
          setIsAuthOpen(true);
        }}
      />

      {/* Source Grounding Document Page Viewer (Slide-out Left Side Drawer) */}
      <SourceDrawer
        isOpen={isDrawerOpen}
        onClose={() => setIsDrawerOpen(false)}
        source={selectedSource}
      />

    </div>
  );
}
