import type { Handle, RequestEvent, ServerInit } from '@sveltejs/kit';
import { constants } from 'node:http2';
import { setTimeout as sleep } from 'node:timers/promises';
import { judgeVisit, reportHit, type RenderedResponse, type VisitVerdict } from '$lib/client';
import { apiBaseUrl, apiOptions } from '$lib/server/api';
import { CONTENT_TYPE_HEADER } from '$lib/server/headers';
import { nginxError } from '$lib/server/nginx';
import { captureVisit, type Visit } from '$lib/server/visit';

// How long a visitor's response may wait for each call to the API: the verdict, then the report.
// The API answers the verdict with a few indexed lookups, and the report before writing
// (/ingest/hits records in the background), so this is only ever reached if the API is down.
const API_TIMEOUT_MS = 2000;

// SvelteKit answers `<path>/__data.json` itself, with its own JSON, for every route: a giveaway. It
// also strips the suffix from `event.url` before this hook runs, so check the raw path.
const SVELTEKIT_DATA_SUFFIX = '__data.json';

/**
 * The path as SvelteKit decodes it to route it, or null if it can't: a path with a percent-encoded
 * byte that isn't UTF-8 (`/%c0`, the overlong `%c0%af` of traversal probes), which SvelteKit
 * answers with its own error page, a giveaway. nginx passes such a path on, so it gets the
 * catch-all's 404. (Returning the result keeps the bundler from dropping the call as unused.)
 */
function decodedPath(pathname: string): string | null {
	try {
		return decodeURI(pathname);
	} catch {
		return null;
	}
}

// Fail at startup, not on the first request that needs the API.
export const init: ServerInit = () => {
	apiBaseUrl();
};

// The verdict when the API can't give one: serve the decoy's own page.
const SERVE_AS_USUAL: VisitVerdict = { banned: false, rule_id: null, response: null };
// The verdict on a banned visitor, from the API or remembered from it.
const REFUSE: VisitVerdict = { banned: true, rule_id: null, response: null };
// The visitors the API last said are banned, so that a ban holds while the API can't answer. It
// grows only with bans an admin made.
const bannedVisitors = new Set<string>();

/**
 * How to answer the visit: refuse it (banned), serve a response rule's answer, or serve the decoy's
 * own page. If the API can't say, a visitor it last said was banned stays banned, and anyone else is
 * served as usual.
 */
async function judge(event: RequestEvent, visit: Visit): Promise<VisitVerdict> {
	const address = event.getClientAddress();
	const result = await judgeVisit({
		...apiOptions(event),
		body: { method: visit.method, path: visit.path, query: visit.query, headers: visit.headers },
		signal: AbortSignal.timeout(API_TIMEOUT_MS)
	});
	if (result.data === undefined) {
		console.error('Failed to ask how to answer a visit', result.error);
		return bannedVisitors.has(address) ? REFUSE : SERVE_AS_USUAL;
	}
	if (result.data.banned) {
		bannedVisitors.add(address);
	} else {
		bannedVisitors.delete(address);
	}
	return result.data;
}

/** A response rule's answer, as the API rendered it, after the delay it asks for. */
async function ruleResponse(rendered: RenderedResponse): Promise<Response> {
	await sleep(rendered.delay_ms);
	const headers = new Headers(rendered.headers);
	headers.set(CONTENT_TYPE_HEADER, rendered.content_type);
	// The API allows no body for statuses that can't have one (204, 205, 304).
	return new Response(rendered.body === '' ? null : rendered.body, {
		status: rendered.status_code,
		headers
	});
}

/**
 * Report one served request to the API, which records it as a honeypot hit. A failure is logged
 * and never changes the visitor's response.
 */
async function reportVisit(
	event: RequestEvent,
	visit: Visit,
	status: number,
	verdict: VisitVerdict
): Promise<void> {
	const result = await reportHit({
		...apiOptions(event),
		body: {
			...visit,
			body: visit.body && Buffer.from(visit.body).toString('base64'),
			status_code: status,
			banned: verdict.banned,
			rule_id: verdict.rule_id
		},
		signal: AbortSignal.timeout(API_TIMEOUT_MS)
	});
	if (result.response?.ok !== true) {
		console.error('Failed to report a decoy hit', visit.path, result.error);
	}
}

// Every request the decoy serves, 404s included, is reported exactly once, with what the visitor
// sent and the status they got. A banned visitor gets nginx's 403 for everything, and a request a
// response rule matches gets the rule's answer (api/src/attenborough/rules.py); both are reported
// too. The report is awaited, not left floating, so none is lost when the server stops.
export const handle: Handle = async ({ event, resolve }) => {
	const visit = await captureVisit(event);
	const verdict = await judge(event, visit);
	let response: Response;
	if (verdict.banned) {
		response = nginxError(constants.HTTP_STATUS_FORBIDDEN);
	} else if (verdict.response !== null) {
		response = await ruleResponse(verdict.response);
	} else if (
		visit.path.endsWith(SVELTEKIT_DATA_SUFFIX) ||
		decodedPath(event.url.pathname) === null
	) {
		response = nginxError(constants.HTTP_STATUS_NOT_FOUND);
	} else {
		response = await resolve(event);
	}
	await reportVisit(event, visit, response.status, verdict);
	return response;
};
