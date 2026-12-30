import { describe, expect, it } from 'vitest';
import { resolveGatewayEndpoints } from './gatewayEndpoints';

const config = { dev: false, host: '0.0.0.0', port: 9555 };

describe('gateway endpoints', () => {
  it.each([
    ['http://127.0.0.1:19055', 'ws://127.0.0.1:19055', 19055],
    ['http://[::1]:8081', 'ws://[::1]:8081', 8081],
    ['https://chat.example.com:9443', 'wss://chat.example.com:9443', 9443],
    ['https://chat.example.com', 'wss://chat.example.com', 443],
    ['http://chat.example.com', 'ws://chat.example.com', 80],
  ] as const)('keeps the built UI at %s on the same gateway as its chat and frames', (url, ws, port) => {
    const page = new URL(url);
    expect(resolveGatewayEndpoints({ ...config, page, host: '127.0.0.1' })).toEqual({
      http: url, ws, gateway: { host: page.hostname, port, secure: page.protocol === 'https:' },
    });
  });

  it('uses the Vite proxy for LAN and respects local direct-socket settings in development', () => {
    const local = { ...config, dev: true, page: new URL('http://localhost:5173') };
    const lan = { ...local, page: new URL('http://192.168.1.30:5173') };
    expect(resolveGatewayEndpoints(local)).toEqual({
      http: 'http://localhost:5173', ws: 'ws://localhost:9555',
      gateway: { host: 'localhost', port: 9555, secure: false },
    });
    expect(resolveGatewayEndpoints({ ...local, wsDirect: '0' }).ws).toBe('ws://localhost:5173');
    expect(resolveGatewayEndpoints(lan).ws).toBe('ws://192.168.1.30:5173');
    expect(resolveGatewayEndpoints({ ...lan, wsDirect: '1' }).ws).toBe('ws://192.168.1.30:9555');
    expect(resolveGatewayEndpoints({ ...local, page: new URL('https://dev.example.com') }).ws)
      .toBe('wss://dev.example.com');
  });

  it('uses the configured address when there is no HTTP window', () => {
    expect(resolveGatewayEndpoints(config).http).toBe('http://127.0.0.1:9555');
    expect(resolveGatewayEndpoints({ ...config, page: new URL('file:///index.html'), host: '::1' }).ws)
      .toBe('ws://[::1]:9555');
  });
});
