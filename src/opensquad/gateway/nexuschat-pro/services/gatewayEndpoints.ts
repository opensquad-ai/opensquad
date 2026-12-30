type Options = {
  page?: Pick<Location, 'protocol' | 'hostname' | 'port'>;
  host: string;
  port: number;
  dev: boolean;
  wsDirect?: string;
};

const loopback = (host: string) => ['localhost', '127.0.0.1', '[::1]', '::1'].includes(host);
const authority = (host: string, port: number | string) => {
  const name = host.includes(':') && !host.startsWith('[') ? '[' + host + ']' : host;
  return port ? name + ':' + port : name;
};

/** The installed UI, HTTP API, browser frames and chat socket belong to one gateway. */
export function resolveGatewayEndpoints({ page, host, port, dev, wsDirect }: Options) {
  const web = page?.hostname && ['http:', 'https:'].includes(page.protocol) ? page : undefined;
  const secure = web?.protocol === 'https:';
  const httpScheme = secure ? 'https://' : 'http://';
  const wsScheme = secure ? 'wss://' : 'ws://';
  const pageHost = web ? authority(web.hostname, web.port) : '';
  if (web && !dev) {
    return {
      http: httpScheme + pageHost,
      ws: wsScheme + pageHost,
      gateway: { host: web.hostname, port: Number(web.port) || (secure ? 443 : 80), secure },
    };
  }

  // Vite serves the UI on a different port. The invitation must still
  // advertise the gateway, while a LAN browser can use the Vite WS proxy.
  const local = !web || loopback(web.hostname);
  const wildcard = host === '0.0.0.0' || host === '::';
  const target = wildcard || (!local && loopback(host)) ? web?.hostname || '127.0.0.1' : host;
  const direct = authority(target, port);
  const mode = String(wsDirect || '').toLowerCase();
  const forceDirect = ['1', 'true', 'on'].includes(mode);
  const forceProxy = ['0', 'false', 'off'].includes(mode);
  const useDirect = !web || (!secure && !forceProxy && (local || forceDirect));
  return {
    http: httpScheme + (pageHost || direct),
    ws: wsScheme + (useDirect ? direct : pageHost),
    gateway: { host: target, port, secure },
  };
}
