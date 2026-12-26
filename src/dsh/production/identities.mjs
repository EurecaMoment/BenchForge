/** Native parent sessions use prefixed IDs; delegated sessions may use bare UUIDs. */
export const SESSION_ID = /^(?:session-[A-Za-z0-9-]+|[0-9A-Fa-f]{8}(?:-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12})$/;
export const isSessionId = value => typeof value === 'string' && SESSION_ID.test(value);
