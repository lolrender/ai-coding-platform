export class ApiError extends Error {
  constructor(status, code, message, details = null) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
    this.details = details;
  }
}

export async function request(method, path, { body, headers = {} } = {}) {
  const init = {
    method,
    credentials: "same-origin",
    headers: { Accept: "application/json", ...headers },
  };
  if (body !== undefined) {
    init.headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(body);
  }

  let response;
  try {
    response = await fetch(path, init);
  } catch {
    throw new ApiError(0, "network_error", "The local server is not reachable.");
  }

  const text = await response.text();
  let payload = null;
  if (text) {
    try {
      payload = JSON.parse(text);
    } catch {
      if (response.ok) {
        throw new ApiError(response.status, "invalid_response", "The server returned an invalid response.");
      }
    }
  }

  if (!response.ok) {
    const detail = payload && payload.error ? payload.error : {};
    throw new ApiError(
      response.status,
      detail.code || "request_failed",
      detail.message || text || `Request failed with status ${response.status}.`,
      detail.details || null,
    );
  }

  return payload;
}
