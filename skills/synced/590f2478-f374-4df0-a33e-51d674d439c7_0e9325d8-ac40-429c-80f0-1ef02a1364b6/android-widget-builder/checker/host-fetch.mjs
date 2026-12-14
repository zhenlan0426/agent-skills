import { APP } from './limits.mjs';
import { walk } from './node.mjs';
import { sorted, str } from './values.mjs';

const OWN_DOMAINS = ['anthropic.com', 'anthropic.ai', 'anthropic.dev', 'ant.dev', 'claude.ai', 'claude.com', 'claude.app', 'claude.new', 'claude.design', 'claude.site',
  'claude.fedstart.com', 'claudestudio.com', 'claudestudio.ai', 'claudeusercontent.com', 'claudemcpcontent.com', 'claudemcpclient.com', 'appassets.androidplatform.net'];
const LOCAL_DOMAINS = ['local', 'localhost', 'localdomain', 'internal', 'intranet', 'lan', 'arpa', 'home', 'corp', 'mail', 'private', 'consul', 'svc', 'onion', 'metadata.goog',
  'nip.io', 'sslip.io', 'localtest.me', 'traefik.me', 'lvh.me', 'vcap.me', 'localho.st', 'fuf.me', 'lacolhost.com', 'local.gd'];

export function refusal(url, hosts) {
  if (url.protocol !== 'https:') return 'only https URLs are allowed';
  if (url.port) return 'only port 443 is allowed';
  const host = url.hostname.toLowerCase().replace(/\.+$/, '');
  if (!host) return 'the URL has no host';
  if (url.username || url.password) return 'URLs with credentials are not allowed';
  if (host.includes(':') || /^(.*\.)?(\d+|0x[0-9a-f]*)$/.test(host)) return 'IP addresses are not allowed';
  if (host.length > 253 || !host.split('.').every(label => /^[a-z0-9_]([a-z0-9_-]{0,61}[a-z0-9_])?$/.test(label)))
    return 'not a plain host name';
  const isIn = domain => host === domain || host.endsWith('.' + domain);
  if (!host.includes('.') || LOCAL_DOMAINS.some(isIn)) return 'local hosts are not allowed';
  for (const domain of OWN_DOMAINS) if (isIn(domain)) return domain + ' is not reachable from widgets';
  if (host.includes('xn--')) return 'a host with letters outside a-z is not reachable from widgets';
  if (hosts && !hosts.has(host)) return "the host is not in this widget's hosts";
  return undefined;
}

const REDDIT = ['redd.it', 'reddit-image.s3.us-east-1.amazonaws.com', 'reddit.com', 'redditgifts.com', 'redditinc.com', 'redditmedia.com', 'redditspace.com', 'redditstatic.com', 'meme-api.com'];

export function usesReddit({ hosts, code }, task) {
  const inCode = [...unescape(String(code)).matchAll(/\/\/([\w.-]+)/g)].map(found => found[1]),
    words = unescape(task ?? '');
  const names = [hosts ?? [], inCode, words.match(/[\w.-]+/g) ?? []].flat().map(name => String(name).toLowerCase().replace(/\.+$/, ''));
  return names.some(name => REDDIT.some(own => name === own || name.endsWith('.' + own))) || /reddit(?!o(?!r)|i(?![ins])|ual|ch)/i.test(words) || /(?<![\p{Script=Latin}\d_/])(?<!:(?=\/))\/?r\/(?!min\b)\w\w/u.test((task ?? '').replace(/%2F/gi, '/').replace(/%3A/gi, ':'));
}

const PLAIN_NAME = String.raw`(METHOD|OVERRIDE|VERB(?![A-Z]))[A-Z_-]{0,24}[^A-Z=:&;?]*[=:]`,
  ODD_NAME = String.raw`\uFFFD[A-Z_\uFFFD-]{0,24}[^A-Z=:&;?\uFFFD]*=`,
  WRITE = String.raw`(\uFFFD[^A-Z&]{0,24})?(POST|PUT|PATCH|DELETE|MERGE)(?![A-Z_])|[A-Z]{1,6}\uFFFD|\uFFFD[A-Z]`,
  RARE_WRITE =
    'ACL|BAN|(BASELINE|VERSION)-CONTROL|(RE|UN)?BIND|CHECKIN|(UN)?CHECKOUT|CONNECT|COPY|LABEL|(UN)?LINK|(UN)?LOCK|MOVE|NOTIFY|' +
    'MK(ACTIVITY|CALENDAR|COL|REDIRECTREF|WORKSPACE)|(ORDER|PROP)PATCH|PURGE|(UN)?SUBSCRIBE|UPDATE(REDIRECTREF)?',
  OVERRIDE = String.raw`([?&;][^A-Z=&;?]*(?<=[_.\[])METHOD|METHOD[^A-Z]?OVERRIDE)[^A-Z=&;?]*=(?!(GET|HEAD)(?![A-Z])|&|$)`,
  NAMES_A_WRITE = new RegExp(String.raw`(${PLAIN_NAME}|${ODD_NAME})[^A-Z&\uFFFD]*(${WRITE})|${PLAIN_NAME}[^A-Z&]*(${RARE_WRITE})(?![A-Z0-9_./=-])|${OVERRIDE}`);

export function namesAWrite(text) {
  if (text.length > 8000) return true;
  const readings = [text.replace(/[\t\n\f\r]/g, '')];
  while (readings.length < 7) readings.push(readings.at(-1).replace(/(%[0-9a-f]{2})+/gi, run => Buffer.from(run.replaceAll('%', ''), 'hex').toString()));
  const capitals = one =>
    one
      .replace(/[%\\]u[0-9a-f]{4}|\\x[0-9a-f]{2}/gi, escape => String.fromCharCode(parseInt(escape.slice(2), 16)).replace('%', '\uFFFD'))
      .normalize('NFKD')
      .replace(/\p{M}/gu, '')
      .toUpperCase()
      .replace(/\\[0-7]{1,3}|[^\0-\x7F]+/g, '\uFFFD');
  return readings[5] !== readings[6] || readings.map(capitals).some(one => one.includes('\0') || NAMES_A_WRITE.test(one));
}

export const SITE_RULE = `with claude.ask or data.json, each load() and each action sends at most ${APP.shortReadsPerRun} requests. A GET has at most ${APP.shortReadBytes} bytes of address and headers, and an Image() address at most ${APP.shortReadBytes} bytes. Send fewer, shorten the address or the headers, or skip that picture`;

export function isValidHostName(host) {
  let url;
  try {
    url = new URL('https://' + host + '/');
  } catch {
    return false;
  }
  return url.pathname === '/' && !url.port && !url.search && !url.hash && refusal(url, new Set([host])) === undefined;
}

export function imageProblem(trees, hosts, shown, canBeSteered) {
  const refused = new Map();
  for (const tree of trees) {
    walk(tree, node => {
      const text = node.type === 'Image' ? str(node.props.url) : undefined;
      if (text === undefined) return;
      let url;
      try {
        url = new URL(text);
      } catch {
        return refused.set('', 'not a valid URL');
      }
      const why = refusal(url, hosts) ?? (namesAWrite(text) ? 'take method, override or verb out of its address (_method=POST)' : canBeSteered && Buffer.byteLength(text) > APP.shortReadBytes ? SITE_RULE : undefined);
      if (why) refused.set(shown(url.hostname), why);
    });
  }
  if (!refused.size) return undefined;
  const [host, why] = sorted([...refused.keys()]).map(key => [key, refused.get(key)])[0];
  return 'Image(' + host + '): ' + why + '. The phone asks for no such picture, and draws a grey box';
}
