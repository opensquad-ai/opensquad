import crypto from 'crypto';
import path from 'path';
import fs from 'fs';
import os from 'os';
import { defineConfig, loadEnv, type Plugin } from 'vite';
import react from '@vitejs/plugin-react';

// 查找 system_config.json：优先工作区，回退到安装目录，再回退到 example 模板，最后使用默认值
function loadSystemConfig(): { ports: Record<string, number>; hosts: Record<string, string> } {
    const defaultConfig = {
        ports: { frontend: 5173, gateway: 8000 },
        hosts: { frontend: '0.0.0.0', gateway: '0.0.0.0' }
    };

    // Helper: try a path, fallback to .example.json, return parsed config or null
    function tryLoadConfig(basePath: string): { ports: Record<string, number>; hosts: Record<string, string> } | null {
        for (const suffix of ['system_config.json', 'system_config.example.json']) {
            const fullPath = path.join(basePath, suffix);
            if (fs.existsSync(fullPath)) {
                try {
                    const data = JSON.parse(fs.readFileSync(fullPath, 'utf-8'));
                    console.log(`[vite.config] Using ${suffix} from: ${fullPath}`);
                    return data;
                } catch (_) {}
            }
        }
        return null;
    }

    // 1. 本安装的工作区指针优先，其次才是被它取代的全局文件。
    //    路径算法必须与 src/opensquad/workspace_utils.py 的 instance_slug() 一致：
    //    sha1(normcase(安装根))[:10]（安装根 = <repo>/src，即 __dirname/../../..），
    //    否则开发服务器会去读桌面版写下的工作区（或反之）。
    try {
        const installRoot = path.resolve(__dirname, '../../..');
        const normcase = (p: string) =>
            process.platform === 'win32' ? path.resolve(p).replace(/\//g, '\\').toLowerCase() : path.resolve(p);
        const slug = crypto.createHash('sha1').update(normcase(installRoot)).digest('hex').slice(0, 10);
        const envInstance = (process.env.OPENSQUAD_INSTANCE || '').trim();
        const candidates = [
            envInstance
                ? path.join(
                      os.homedir(),
                      '.opensquad',
                      'instances',
                      envInstance.replace(/[^A-Za-z0-9_-]/g, '-').slice(0, 40),
                      'last_workspace.json',
                  )
                : null,
            path.join(os.homedir(), '.opensquad', 'instances', slug, 'last_workspace.json'),
            path.join(os.homedir(), '.opensquad', 'last_workspace.json'),
        ].filter(Boolean) as string[];

        for (const lastWsFile of candidates) {
            if (!fs.existsSync(lastWsFile)) continue;
            const wsData = JSON.parse(fs.readFileSync(lastWsFile, 'utf-8'));
            const wsPath = wsData?.last_workspace;
            if (wsPath) {
                const cfg = tryLoadConfig(wsPath);
                if (cfg) return cfg;
            }
        }
    } catch (_) {}

    // 2. 回退：安装目录
    const installDir = path.resolve(__dirname, '../../../');
    const cfg = tryLoadConfig(installDir);
    if (cfg) return cfg;

    // 3. 兜底：使用默认值
    console.warn('[vite.config] system_config.json/example not found, using default ports (frontend:5173, gateway:8000)');
    return defaultConfig;
}

function loadAppVersion(): string {
    // Source of truth: pyproject.toml. The package's `__version__` in
    // src/opensquad/__init__.py is a hand-maintained fallback used only when
    // pyproject.toml is unavailable; choosing __init__.py first invites
    // drift (the original bug — UI showed v0.1.1 long after pyproject.toml
    // had moved on to 0.3.0.dev0).
    const pyproject = path.resolve(__dirname, '../../../../pyproject.toml');
    if (fs.existsSync(pyproject)) {
        try {
            const text = fs.readFileSync(pyproject, 'utf-8');
            const match = text.match(/^version\s*=\s*["']([^"']+)["']/m);
            if (match) return match[1];
        } catch (_) {}
    }
    const initPy = path.resolve(__dirname, '../../../opensquad/__init__.py');
    if (fs.existsSync(initPy)) {
        try {
            const text = fs.readFileSync(initPy, 'utf-8');
            const match = text.match(/^__version__\s*=\s*["']([^"']+)["']/m);
            if (match) return match[1];
        } catch (_) {}
    }
    return '0.0.0';
}

// Check the actual static import graph, including shared transitive imports.
// Ignoring a preload tag alone cannot keep a statically imported library lazy.
function guardLazyDiagrams(): Plugin {
    return {
        name: 'guard-lazy-diagrams',
        apply: 'build',
        generateBundle(_, bundle) {
            const seen = new Set<string>();
            const visit = (file: string) => {
                const chunk = bundle[file];
                if (!chunk || chunk.type !== 'chunk' || seen.has(file)) return;
                seen.add(file);
                if (chunk.name === 'vendor-mermaid' || chunk.moduleIds.some(id =>
                    id.split('/node_modules/').pop()?.startsWith('mermaid/'),
                )) {
                    this.error('Mermaid entered the initial bundle through a static import: ' + file);
                }
                chunk.imports.forEach(visit);
            };
            for (const chunk of Object.values(bundle)) {
                if (chunk.type === 'chunk' && chunk.isEntry) visit(chunk.fileName);
            }
        },
    };
}

const rawConfig = loadSystemConfig();

// 映射到旧的配置结构，并对缺失字段提供安全默认值
const frontendConfig = {
    port: rawConfig?.ports?.frontend ?? 5173,
    host: rawConfig?.hosts?.frontend || '0.0.0.0',
    strict_port: true
};
const backendConfig = {
    host: rawConfig?.hosts?.gateway || '127.0.0.1',
    port: rawConfig?.ports?.gateway ?? 8000
};

export default defineConfig(({ mode }) => {
    const env = loadEnv(mode, '.', '');
    // 读取环境变量（来自 .env.local），回退到 system_config.json 的值，再回退到硬编码默认
    const backendHost = env.VITE_BACKEND_HOST || (backendConfig.host === '0.0.0.0' ? '127.0.0.1' : backendConfig.host);
    const backendPort = env.VITE_BACKEND_PORT || backendConfig.port;
    const backendUrl = `http://${backendHost}:${backendPort}`;

    // Force LAN-accessible frontend binding unless explicitly overridden by env
    const frontendHost = env.VITE_FRONTEND_HOST || (frontendConfig.host === '127.0.0.1' || frontendConfig.host === 'localhost' ? '0.0.0.0' : frontendConfig.host);

    return {
      server: {
        fs: {
          allow: [
            path.resolve(__dirname),
            path.resolve(__dirname, '../../../plugins')
          ]
        },
        port: frontendConfig.port,
        host: frontendHost,
        strictPort: frontendConfig.strict_port ?? true,
        hmr: true,
        proxy: {
          // Launcher-direct routes (bypass gateway for working-directory etc.)
          '/api/launcher': {
            target: `http://${backendHost}:9600`,
            changeOrigin: true,
            rewrite: (p: string) => p.replace(/^\/api\/launcher/, ''),
          },
          '/api': {
            target: backendUrl,
            changeOrigin: true,
          },
          '/uploads': {
            target: backendUrl,
            changeOrigin: true,
          },
          // Agent WebSocket — LAN still proxies via Vite; local DEV clients
          // prefer direct :gateway (see api.ts getWsAuthority) to avoid
          // Vite WS proxy CONNECTING hangs after long uptime.
          '/ai-web': {
            target: backendUrl,
            changeOrigin: true,
            ws: true,
            timeout: 60_000,
            proxyTimeout: 60_000,
          },
          // Group-chat WebSocket. It shares WS_BASE_URL with /ai-web, so a LAN
          // page (whose authority is the Vite port) dials /ws here. Without this
          // entry that request 404'd at Vite and group messages stopped arriving
          // live — only the local-direct path masked it.
          '/ws': {
            target: backendUrl,
            changeOrigin: true,
            ws: true,
            timeout: 60_000,
            proxyTimeout: 60_000,
          },
        }
      },
      plugins: [react(), guardLazyDiagrams()],
      define: {
        'import.meta.env.VITE_APP_VERSION': JSON.stringify(loadAppVersion()),
      },
      resolve: {
        alias: {
          '@': path.resolve(__dirname, '.'),
          '@plugins': path.resolve(__dirname, '../../../plugins'),
        }
      },
      build: {
        chunkSizeWarningLimit: 500,
        modulePreload: {
          // Supported browsers implement modulepreload natively.
          polyfill: false,
        },
        rollupOptions: {
          output: {
            manualChunks(id, { getModuleInfo }) {
              // Both Markdown sanitization and the dynamic-import helper are on
              // the entry path. Rollup otherwise puts them inside the lazy graph
              // chunk, which creates a static import even without preload links.
              if (id.includes('node_modules/dompurify/') || id.includes('vite/preload-helper')) {
                return 'vendor-shared';
              }
              // React core
              if (id.includes('node_modules/react-dom') || id.includes('node_modules/react/') || id.includes('node_modules/scheduler/')) {
                return 'vendor-react';
              }
              // i18next
              if (id.includes('node_modules/i18next') || id.includes('node_modules/react-i18next')) {
                return 'vendor-i18n';
              }
              // Marked + highlight.js
              if (id.includes('node_modules/marked') || id.includes('node_modules/highlight.js')) {
                return 'vendor-markdown';
              }
              // Group only tree-shaken icon implementations. Grouping the barrel
              // pulls in the entire library, leaving each icon separate costs
              // dozens of small shared requests when opening Code.
              if (id.includes('node_modules/lucide-react')) {
                if (id.includes('/icons/') && getModuleInfo(id)?.isIncluded) return 'shared-icons';
                return undefined;
              }
              // Recharts (the token-statistics charts) + the deps only it pulls.
              // This chunk must stay lazy — it is reachable only from the
              // dynamically-imported stats page, so any package also imported by
              // an eagerly-loaded module must NOT be listed, or the whole chunk
              // joins the first paint. Deliberately excluded:
              //   * es-toolkit — also imported by an eager module (verified: with
              //     it listed this chunk appeared in index.html's preload)
              //   * react-is   — recharts peer, needed eagerly elsewhere
              //   * d3-* stays with the lazy Mermaid graph dependencies.
              if (
                id.includes('node_modules/recharts')
                || id.includes('node_modules/victory-vendor')
                || id.includes('node_modules/decimal.js-light')
                || id.includes('node_modules/@reduxjs')
                || id.includes('node_modules/redux')
                || id.includes('node_modules/immer')
                || id.includes('node_modules/reselect')
              ) {
                return 'vendor-charts';
              }
              // Mermaid + its whole dependency tree (cytoscape, d3, dagre,
              // katex, …). mermaidHydrate already loads mermaid via
              // dynamic import; grouping it here keeps the huge graph libraries
              // out of vendor-other so they are only fetched when a chat
              // message actually contains a mermaid block.
              if (
                id.includes('node_modules/mermaid')
                || id.includes('node_modules/@mermaid-js')
                || id.includes('node_modules/cytoscape')
                || id.includes('node_modules/d3')
                || id.includes('node_modules/dagre')
                || id.includes('node_modules/katex')
                || id.includes('node_modules/dayjs')
                || id.includes('node_modules/khroma')
                || id.includes('node_modules/non-layered-tidy-tree-layout')
                || id.includes('node_modules/@braintree')
                || id.includes('node_modules/stylis')
                || id.includes('node_modules/uqr')
                || id.includes('node_modules/ts-dedent')
                || id.includes('node_modules/he')
                || id.includes('node_modules/layout-elk')
                || id.includes('node_modules/elkjs')
                || id.includes('node_modules/@zenuml')
              ) {
                return 'vendor-mermaid';
              }
              // TipTap / ProseMirror rich-text editor — kept in vendor-other.
              // Splitting the prosemirror-* packages into their own chunk
              // breaks their cross-package circular imports at module init
              // (Fragment/Node undefined at runtime), so we do NOT split them;
              // FileDocumentEditor stays lazy but resolves against vendor-other.
              // Other dependencies
              if (id.includes('node_modules/')) {
                return 'vendor-other';
              }
            }
          }
        }
      }
    };
});
