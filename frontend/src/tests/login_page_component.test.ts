import { after, before, describe, it } from 'node:test';
import assert from 'node:assert/strict';
import path from 'node:path';
import React from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { MemoryRouter, useLocation } from 'react-router-dom';
import { createServer, type ViteDevServer } from 'vite';

/**
 * Minimal in-memory DOM shim sufficient for React 19 `createRoot` + `React.act`
 * component mounting and `<form>` submission without adding external DOM packages.
 */
class MiniEvent {
  type: string;
  bubbles: boolean;
  cancelable: boolean;
  defaultPrevented = false;
  target: MiniNode | null = null;
  currentTarget: MiniNode | null = null;
  constructor(type: string, opts: { bubbles?: boolean; cancelable?: boolean } = {}) {
    this.type = type;
    this.bubbles = opts.bubbles !== false;
    this.cancelable = Boolean(opts.cancelable);
  }
  preventDefault() {
    this.defaultPrevented = true;
  }
  stopPropagation() {}
}

class MiniNode {
  nodeType: number;
  nodeName: string;
  tagName: string;
  childNodes: MiniNode[] = [];
  parentNode: MiniNode | null = null;
  style: Record<string, string> = {};
  attributes: Record<string, string> = {};
  _listeners: Record<string, Array<(e: MiniEvent) => void>> = {};
  nodeValue = '';
  ownerDocument: MiniDocument | null = null;
  namespaceURI = 'http://www.w3.org/1999/xhtml';
  value = '';
  disabled = false;
  type = '';
  className = '';
  href = '';

  constructor(nodeType: number, nodeName = '') {
    this.nodeType = nodeType;
    this.nodeName = nodeName;
    this.tagName = nodeName;
  }

  get firstChild(): MiniNode | null {
    return this.childNodes[0] || null;
  }
  get lastChild(): MiniNode | null {
    return this.childNodes[this.childNodes.length - 1] || null;
  }
  get nextSibling(): MiniNode | null {
    if (!this.parentNode) return null;
    const idx = this.parentNode.childNodes.indexOf(this);
    return idx >= 0 ? this.parentNode.childNodes[idx + 1] || null : null;
  }
  get textContent(): string {
    if (this.nodeType === 3) return this.nodeValue;
    return this.childNodes.map((c) => c.textContent).join('');
  }
  set textContent(v: string) {
    this.childNodes = [];
    if (v) {
      const txt = new MiniNode(3, '#text');
      txt.nodeValue = String(v);
      txt.ownerDocument = this.ownerDocument;
      txt.parentNode = this;
      this.childNodes.push(txt);
    }
  }
  appendChild(child: MiniNode): MiniNode {
    if (child.parentNode) child.parentNode.removeChild(child);
    child.parentNode = this;
    child.ownerDocument = this.ownerDocument;
    this.childNodes.push(child);
    return child;
  }
  insertBefore(newChild: MiniNode, refChild: MiniNode | null): MiniNode {
    if (!refChild) return this.appendChild(newChild);
    if (newChild.parentNode) newChild.parentNode.removeChild(newChild);
    const idx = this.childNodes.indexOf(refChild);
    if (idx === -1) return this.appendChild(newChild);
    newChild.parentNode = this;
    newChild.ownerDocument = this.ownerDocument;
    this.childNodes.splice(idx, 0, newChild);
    return newChild;
  }
  removeChild(child: MiniNode): MiniNode {
    const idx = this.childNodes.indexOf(child);
    if (idx >= 0) {
      this.childNodes.splice(idx, 1);
      child.parentNode = null;
    }
    return child;
  }
  setAttribute(k: string, v: string) {
    this.attributes[k] = String(v);
    if (k === 'type') this.type = String(v);
    if (k === 'href') this.href = String(v);
    if (k === 'value') this.value = String(v);
  }
  removeAttribute(k: string) {
    delete this.attributes[k];
  }
  addEventListener(type: string, fn: (e: MiniEvent) => void) {
    (this._listeners[type] = this._listeners[type] || []).push(fn);
  }
  removeEventListener(type: string, fn: (e: MiniEvent) => void) {
    if (this._listeners[type]) {
      this._listeners[type] = this._listeners[type].filter((f) => f !== fn);
    }
  }
  dispatchEvent(evt: MiniEvent): boolean {
    evt.target = evt.target || this;
    evt.currentTarget = this;
    for (const fn of this._listeners[evt.type] || []) {
      fn(evt);
    }
    if (this.parentNode && evt.bubbles) {
      this.parentNode.dispatchEvent(evt);
    }
    return !evt.defaultPrevented;
  }
  contains(node: MiniNode | null): boolean {
    let cur = node;
    while (cur) {
      if (cur === this) return true;
      cur = cur.parentNode;
    }
    return false;
  }
  focus() {}
  getBoundingClientRect() {
    return { top: 0, left: 0, width: 0, height: 0 };
  }
}

class MiniIFrame extends MiniNode {}

class MiniDocument extends MiniNode {
  documentElement: MiniNode;
  body: MiniNode;
  defaultView: unknown;
  constructor() {
    super(9, '#document');
    this.ownerDocument = this;
    this.documentElement = new MiniNode(1, 'HTML');
    this.documentElement.ownerDocument = this;
    this.body = new MiniNode(1, 'BODY');
    this.body.ownerDocument = this;
  }
  createElement(tag: string): MiniNode {
    const n = new MiniNode(1, String(tag).toUpperCase());
    n.ownerDocument = this;
    return n;
  }
  createElementNS(_ns: string, tag: string): MiniNode {
    const n = new MiniNode(1, String(tag));
    n.ownerDocument = this;
    return n;
  }
  createTextNode(txt: string): MiniNode {
    const n = new MiniNode(3, '#text');
    n.nodeValue = String(txt);
    n.ownerDocument = this;
    return n;
  }
  createComment(txt: string): MiniNode {
    const n = new MiniNode(8, '#comment');
    n.nodeValue = String(txt);
    n.ownerDocument = this;
    return n;
  }
}

function findNodes(root: MiniNode, pred: (n: MiniNode) => boolean): MiniNode[] {
  const out: MiniNode[] = [];
  if (pred(root)) out.push(root);
  for (const child of root.childNodes) {
    out.push(...findNodes(child, pred));
  }
  return out;
}

describe('AUD-10.35-02: LoginPage Component-Level Regression Suite', () => {
  const g = globalThis as unknown as Record<string, unknown>;
  let viteServer: ViteDevServer;
  let LoginPageComp: React.ComponentType;
  let AuthProviderComp: React.ComponentType<{ children: React.ReactNode }>;
  let OfferCardComp: React.ComponentType<Record<string, unknown>>;
  let apiClientRef: { defaults: { adapter?: unknown } };
  let storageMap: Map<string, string>;
  let doc: MiniDocument;

  const savedGlobals: Record<string, unknown> = {};
  const globalKeys = [
    'IS_REACT_ACT_ENVIRONMENT',
    'document',
    'window',
    'HTMLElement',
    'HTMLIFrameElement',
    'Element',
    'Node',
    'localStorage',
  ];

  before(async () => {
    for (const k of globalKeys) {
      savedGlobals[k] = g[k];
    }

    doc = new MiniDocument();
    storageMap = new Map();
    const fakeWindow = {
      document: doc,
      navigator: globalThis.navigator,
      location: { href: 'http://localhost/login', pathname: '/login', search: '', hash: '' },
      addEventListener: () => {},
      removeEventListener: () => {},
      HTMLElement: MiniNode,
      HTMLIFrameElement: MiniIFrame,
      Element: MiniNode,
      Node: MiniNode,
      Event: MiniEvent,
    };
    doc.defaultView = fakeWindow;

    g.IS_REACT_ACT_ENVIRONMENT = true;
    g.document = doc;
    g.window = fakeWindow;
    g.HTMLElement = MiniNode;
    g.HTMLIFrameElement = MiniIFrame;
    g.Element = MiniNode;
    g.Node = MiniNode;
    g.localStorage = {
      getItem: (k: string) => (storageMap.has(k) ? storageMap.get(k)! : null),
      setItem: (k: string, v: string) => storageMap.set(k, String(v)),
      removeItem: (k: string) => {
        storageMap.delete(k);
      },
      clear: () => storageMap.clear(),
    };

    viteServer = await createServer({
      root: path.resolve('.'),
      server: { middlewareMode: true },
      appType: 'custom',
      optimizeDeps: { noDiscovery: true },
      ssr: { external: ['react', 'react-dom', 'react-router-dom', 'lucide-react', 'axios'] },
    });

    const loginMod = await viteServer.ssrLoadModule('/src/pages/LoginPage.tsx');
    const authMod = await viteServer.ssrLoadModule('/src/context/AuthContext.tsx');
    const apiMod = await viteServer.ssrLoadModule('/src/services/api.ts');
    const offerCardMod = await viteServer.ssrLoadModule('/src/components/OfferCard.tsx');

    LoginPageComp = loginMod.LoginPage;
    AuthProviderComp = authMod.AuthProvider;
    apiClientRef = apiMod.apiClient;
    OfferCardComp = offerCardMod.OfferCard;
  });

  after(async () => {
    if (viteServer) {
      await viteServer.close();
    }
    for (const k of globalKeys) {
      if (savedGlobals[k] === undefined) {
        delete g[k];
      } else {
        g[k] = savedGlobals[k];
      }
    }
  });

  async function mountLogin(options: {
    token?: string | null;
    strictMode?: boolean;
    adapter: (cfg: { url?: string; method?: string; data?: string }) => Promise<{ data: unknown }>;
  }) {
    storageMap.clear();
    if (options.token) {
      storageMap.set('ct_token', options.token);
    }
    const prevAdapter = apiClientRef.defaults.adapter;
    apiClientRef.defaults.adapter = async (cfg: { url?: string; method?: string; data?: string }) => {
      const payload = await options.adapter(cfg);
      return { data: payload.data, status: 200, statusText: 'OK', headers: {}, config: cfg };
    };

    const observedPaths: string[] = [];
    const renderPhasePaths: string[] = [];
    const consoleErrors: string[] = [];
    const origConsoleError = console.error;
    console.error = (...args: unknown[]) => {
      consoleErrors.push(args.map(String).join(' '));
    };

    function LocationSpy() {
      const loc = useLocation();
      renderPhasePaths.push(loc.pathname);
      if (observedPaths[observedPaths.length - 1] !== loc.pathname) {
        observedPaths.push(loc.pathname);
      }
      return null;
    }

    const container = doc.createElement('div');
    const root: Root = createRoot(container as unknown as HTMLElement);

    const buildTree = () => {
      const core = React.createElement(
        AuthProviderComp,
        null,
        React.createElement(
          MemoryRouter,
          { initialEntries: ['/login'] },
          React.createElement(LoginPageComp, null),
          React.createElement(LocationSpy, null)
        )
      );
      return options.strictMode ? React.createElement(React.StrictMode, null, core) : core;
    };

    await (React.act as (cb: () => Promise<void>) => Promise<void>)(async () => {
      root.render(buildTree());
    });

    const unmount = async () => {
      await (React.act as (cb: () => Promise<void>) => Promise<void>)(async () => {
        root.unmount();
      });
      apiClientRef.defaults.adapter = prevAdapter;
      console.error = origConsoleError;
    };

    return {
      container,
      root,
      buildTree,
      observedPaths,
      renderPhasePaths,
      consoleErrors,
      currentPath: () => observedPaths[observedPaths.length - 1],
      unmount,
    };
  }

  it('keeps unauthenticated users on /login and renders the sign-in form cleanly', async () => {
    const h = await mountLogin({
      token: null,
      adapter: async () => {
        throw new Error('Unexpected API call without token');
      },
    });
    try {
      assert.equal(h.currentPath(), '/login');
      assert.equal(h.observedPaths.length, 1);
      assert.equal(h.consoleErrors.length, 0);
      const inputs = findNodes(h.container, (n) => n.tagName === 'INPUT');
      assert.equal(inputs.length, 2);
      assert.match(h.container.textContent, /Sign in/i);
    } finally {
      await h.unmount();
    }
  });

  it('redirects authenticated buyer to /buyer and authenticated seller to /seller via useEffect without render-phase errors', async () => {
    const buyer = await mountLogin({
      token: 'tok-buyer',
      adapter: async () => ({
        data: { id: 'b1', email: 'b@example.com', display_name: 'Buyer', primary_role: 'buyer', roles: ['buyer'], created_at: '2026-01-01T00:00:00Z' },
      }),
    });
    try {
      assert.equal(buyer.renderPhasePaths[0], '/login');
      assert.equal(buyer.currentPath(), '/buyer');
      assert.equal(buyer.consoleErrors.length, 0);
    } finally {
      await buyer.unmount();
    }

    const seller = await mountLogin({
      token: 'tok-seller',
      adapter: async () => ({
        data: { id: 's1', email: 's@example.com', display_name: 'Seller', primary_role: 'seller', roles: ['seller'], created_at: '2026-01-01T00:00:00Z' },
      }),
    });
    try {
      assert.equal(seller.renderPhasePaths[0], '/login');
      assert.equal(seller.currentPath(), '/seller');
      assert.equal(seller.consoleErrors.length, 0);
    } finally {
      await seller.unmount();
    }
  });

  it('does not redirect during loading hydration and stays on /login when token is expired or invalid', async () => {
    let resolveMe!: (v: { data: unknown }) => void;
    const pendingPromise = new Promise<{ data: unknown }>((r) => {
      resolveMe = r;
    });

    const hydrating = await mountLogin({
      token: 'tok-pending',
      adapter: () => pendingPromise,
    });
    try {
      // During pending hydration (loading=true, user=null), route remains /login
      assert.equal(hydrating.currentPath(), '/login');
      assert.equal(hydrating.consoleErrors.length, 0);

      // Resolving hydration as seller triggers post-render redirect to /seller
      await (React.act as (cb: () => Promise<void>) => Promise<void>)(async () => {
        resolveMe({
          data: { id: 's2', email: 's2@example.com', display_name: 'Seller2', primary_role: 'seller', roles: ['seller'], created_at: '2026-01-01T00:00:00Z' },
        });
      });
      assert.equal(hydrating.currentPath(), '/seller');
      assert.equal(hydrating.consoleErrors.length, 0);
    } finally {
      await hydrating.unmount();
    }

    // Expired/rejected /users/me falls back cleanly to /login form
    const expired = await mountLogin({
      token: 'tok-expired',
      adapter: async () => {
        throw Object.assign(new Error('Unauthorized'), { response: { status: 401 } });
      },
    });
    try {
      assert.equal(expired.currentPath(), '/login');
      assert.equal(expired.consoleErrors.length, 0);
      assert.equal(findNodes(expired.container, (n) => n.tagName === 'INPUT').length, 2);
    } finally {
      await expired.unmount();
    }
  });

  it('prevents redirect loops on repeated renders and handles React StrictMode cleanly', async () => {
    const strictBuyer = await mountLogin({
      token: 'tok-strict',
      strictMode: true,
      adapter: async () => ({
        data: { id: 'b3', email: 'b3@example.com', display_name: 'StrictBuyer', primary_role: 'buyer', roles: ['buyer'], created_at: '2026-01-01T00:00:00Z' },
      }),
    });
    try {
      assert.equal(strictBuyer.currentPath(), '/buyer');
      assert.deepEqual(strictBuyer.observedPaths, ['/login', '/buyer']);
      assert.equal(strictBuyer.consoleErrors.length, 0);

      // Re-render repeatedly -> must remain on /buyer without toggling back to /login
      await (React.act as (cb: () => Promise<void>) => Promise<void>)(async () => {
        strictBuyer.root.render(strictBuyer.buildTree());
      });
      assert.deepEqual(strictBuyer.observedPaths, ['/login', '/buyer']);
      assert.equal(strictBuyer.consoleErrors.length, 0);
    } finally {
      await strictBuyer.unmount();
    }
  });

  it('submits the login form for a seller and routes directly to /seller without hardcoded /buyer flicker', async () => {
    const h = await mountLogin({
      token: null,
      adapter: async (cfg) => {
        if (cfg.url === '/auth/login') {
          return { data: { access_token: 'fresh-seller-jwt', token_type: 'bearer' } };
        }
        if (cfg.url === '/users/me') {
          return {
            data: { id: 's-login', email: 'seller@example.com', display_name: 'Seller', primary_role: 'seller', roles: ['seller'], created_at: '2026-01-01T00:00:00Z' },
          };
        }
        throw new Error(`Unexpected endpoint: ${cfg.url}`);
      },
    });
    try {
      const inputs = findNodes(h.container, (n) => n.tagName === 'INPUT');
      const forms = findNodes(h.container, (n) => n.tagName === 'FORM');
      assert.equal(inputs.length, 2);
      assert.equal(forms.length, 1);

      const getReactProps = (node: MiniNode) => {
        const key = Object.keys(node as unknown as Record<string, unknown>).find((k) => k.startsWith('__reactProps$'));
        return key ? ((node as unknown as Record<string, Record<string, (e: unknown) => void>>)[key]) : undefined;
      };

      await (React.act as (cb: () => Promise<void>) => Promise<void>)(async () => {
        getReactProps(inputs[0])?.onChange?.({ target: { value: 'seller@example.com' } });
        getReactProps(inputs[1])?.onChange?.({ target: { value: 'StrongPass123!' } });
      });

      await (React.act as (cb: () => Promise<void>) => Promise<void>)(async () => {
        await getReactProps(forms[0])?.onSubmit?.({ preventDefault() {} });
      });

      assert.deepEqual(h.observedPaths, ['/login', '/seller']);
      assert.equal(h.consoleErrors.length, 0);
    } finally {
      await h.unmount();
    }
  });

  it('renders OfferCard deadlines using formatUnixTimestampDisplay without Invalid Date', async () => {
    const baseOffer = {
      id: 'off-1',
      requirement_id: 'req-1',
      seller_id: 'seller-1',
      price_eth: 10,
      price_base_units: '10000000',
      currency: 'USDC',
      token_decimals: 6,
      terms: 'Deliver signed audit report.',
      status: 'pending',
      created_at: '2026-01-01T00:00:00Z',
    };

    const renderOffer = async (deadline: unknown) => {
      const container = doc.createElement('div');
      const root: Root = createRoot(container as unknown as HTMLElement);
      await (React.act as (cb: () => Promise<void>) => Promise<void>)(async () => {
        root.render(
          React.createElement(OfferCardComp, {
            offer: { ...baseOffer, delivery_deadline: deadline },
            viewerRole: 'buyer',
          })
        );
      });
      const text = container.textContent;
      await (React.act as (cb: () => Promise<void>) => Promise<void>)(async () => {
        root.unmount();
      });
      return text;
    };

    const oversizedText = await renderOffer(9_000_000_000_000);
    assert.doesNotMatch(oversizedText, /Invalid Date/);
    assert.match(oversizedText, /Unix 9000000000000/);

    const invalidText = await renderOffer(Number.NaN);
    assert.doesNotMatch(invalidText, /Invalid Date/);
    assert.match(invalidText, /Unavailable/);
  });
});
