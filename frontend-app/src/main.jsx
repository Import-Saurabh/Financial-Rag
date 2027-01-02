import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import { ClerkProvider, useAuth, useClerk } from '@clerk/react';
import './index.css';
import App from './App.jsx';

const clerkPublishableKey = import.meta.env.VITE_CLERK_PUBLISHABLE_KEY || '';

function ClerkAppWrapper() {
  const { signOut } = useClerk();
  const { isLoaded, isSignedIn, getToken } = useAuth();
  return (
    <App
      isClerkConfigured={true}
      onClerkSignOut={() => signOut()}
      clerkAuth={{ isLoaded, isSignedIn, getToken, signOut }}
    />
  );
}

createRoot(document.getElementById('root')).render(
  <StrictMode>
    {clerkPublishableKey ? (
      <ClerkProvider publishableKey={clerkPublishableKey} afterSignOutUrl="/">
        <ClerkAppWrapper />
      </ClerkProvider>
    ) : (
      <App isClerkConfigured={false} />
    )}
  </StrictMode>,
);
