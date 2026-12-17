//! HTTP/1.1 fallback client using httparse.
//!
//! Used when ALPN negotiates `http/1.1` instead of `h2`.

use tokio::io::{AsyncReadExt, AsyncWriteExt};

use crate::net::error::NetError;

/// Raw HTTP/1.1 response before decompression.
pub struct RawResponse {
    pub status: u16,
    pub status_text: String,
    pub headers: Vec<(String, String)>,
    pub body: Vec<u8>,
    /// True only when the response framing proves that the underlying
    /// HTTP/1.1 stream is synchronized and may be safely reused.
    pub connection_reusable: bool,
}

/// Send an HTTP/1.1 GET request over a stream.
pub async fn send_get<S>(
    stream: &mut S,
    host: &str,
    path: &str,
    headers: &[(String, String)],
) -> Result<RawResponse, NetError>
where
    S: AsyncReadExt + AsyncWriteExt + Unpin,
{
    send_request(stream, "GET", host, path, headers, None).await
}

/// Send an HTTP/1.1 POST request over a stream.
pub async fn send_post<S>(
    stream: &mut S,
    host: &str,
    path: &str,
    headers: &[(String, String)],
    body: &[u8],
) -> Result<RawResponse, NetError>
where
    S: AsyncReadExt + AsyncWriteExt + Unpin,
{
    send_request(stream, "POST", host, path, headers, Some(body)).await
}

async fn send_request<S>(
    stream: &mut S,
    method: &str,
    host: &str,
    path: &str,
    headers: &[(String, String)],
    body: Option<&[u8]>,
) -> Result<RawResponse, NetError>
where
    S: AsyncReadExt + AsyncWriteExt + Unpin,
{
    // Build the request using Title-Case names and specific order for H1.
    // Real Chrome H1 order: Host, Connection, (Content-Length), then others.
    let mut request = format!("{method} {path} HTTP/1.1\r\n");
    request.push_str(&format!("Host: {host}\r\n"));
    request.push_str("Connection: keep-alive\r\n");

    if let Some(body) = body {
        request.push_str(&format!("Content-Length: {}\r\n", body.len()));
    }

    for (name, value) in headers {
        let lk = name.to_lowercase();
        // Skip headers we already added or pseudo-headers from H2 layer
        if lk == "host" || lk == "connection" || lk == "content-length" || lk.starts_with(':') {
            continue;
        }

        // Normalize casing to Title-Case for H1 (e.g., user-agent -> User-Agent)
        let h1_name = normalize_h1_header_name(name);
        request.push_str(&format!("{h1_name}: {value}\r\n"));
    }
    request.push_str("\r\n");

    stream
        .write_all(request.as_bytes())
        .await
        .map_err(|e| NetError::Http(format!("failed to write request: {e}")))?;

    if let Some(body) = body {
        stream
            .write_all(body)
            .await
            .map_err(|e| NetError::Http(format!("failed to write body: {e}")))?;
    }

    stream
        .flush()
        .await
        .map_err(|e| NetError::Http(format!("failed to flush: {e}")))?;

    // Read the response
    read_response(stream).await
}

async fn read_response<S>(stream: &mut S) -> Result<RawResponse, NetError>
where
    S: AsyncReadExt + Unpin,
{
    let mut buf = Vec::with_capacity(8192);

    loop {
        let header_len = read_header_block(stream, &mut buf).await?;

        let mut parsed_headers = [httparse::EMPTY_HEADER; 128];
        let mut response = httparse::Response::new(&mut parsed_headers);
        let parsed = response
            .parse(&buf[..header_len])
            .map_err(|e| NetError::Http(format!("failed to parse response: {e}")))?;
        if !parsed.is_complete() {
            return Err(NetError::Http("incomplete response headers".into()));
        }

        let status = response
            .code
            .ok_or_else(|| NetError::Http("response missing status code".into()))?;
        let status_text = response.reason.unwrap_or("").to_string();

        let mut headers: Vec<(String, String)> = Vec::new();
        let mut content_length: Option<usize> = None;
        let mut chunked = false;
        let mut connection_close = false;

        for header in response.headers.iter() {
            let name = header.name.to_ascii_lowercase();
            let value = String::from_utf8_lossy(header.value).to_string();
            if name == "content-length" {
                let parsed = value.trim().parse::<usize>().map_err(|e| {
                    NetError::Http(format!("invalid content-length '{value}': {e}"))
                })?;
                match content_length {
                    Some(existing) if existing != parsed => {
                        return Err(NetError::Http("conflicting content-length headers".into()));
                    }
                    _ => content_length = Some(parsed),
                }
            }
            if name == "transfer-encoding"
                && value
                    .split(',')
                    .any(|token| token.trim().eq_ignore_ascii_case("chunked"))
            {
                chunked = true;
            }
            if name == "connection"
                && value
                    .split(',')
                    .any(|token| token.trim().eq_ignore_ascii_case("close"))
            {
                connection_close = true;
            }
            headers.push((name, value));
        }

        buf.drain(..header_len);

        // 1xx responses other than 101 are informational and are followed by
        // the final response on the same connection. Preserve any bytes already
        // read beyond the informational header and continue parsing them.
        if (100..200).contains(&status) && status != 101 {
            continue;
        }

        if status == 101 {
            return Ok(RawResponse {
                status,
                status_text,
                headers,
                body: Vec::new(),
                connection_reusable: false,
            });
        }

        let bodyless = status == 204 || status == 304;
        let (body, self_delimited) = if bodyless {
            if !buf.is_empty() {
                return Err(NetError::Http(format!(
                    "unexpected buffered bytes after bodyless response: {}",
                    buf.len()
                )));
            }
            (Vec::new(), true)
        } else if chunked {
            (read_chunked_body(stream, &mut buf).await?, true)
        } else if let Some(len) = content_length {
            (read_content_length_body(stream, &mut buf, len).await?, true)
        } else {
            (read_until_close(stream, &buf).await?, false)
        };

        return Ok(RawResponse {
            status,
            status_text,
            headers,
            body,
            connection_reusable: self_delimited && !connection_close,
        });
    }
}

async fn read_header_block<S>(stream: &mut S, buf: &mut Vec<u8>) -> Result<usize, NetError>
where
    S: AsyncReadExt + Unpin,
{
    loop {
        if let Some(pos) = find_header_end(buf) {
            return Ok(pos + 4);
        }
        if buf.len() > 65536 {
            return Err(NetError::Http("headers too large".to_string()));
        }

        let mut tmp = [0u8; 4096];
        let n = stream
            .read(&mut tmp)
            .await
            .map_err(|e| NetError::Http(format!("read error: {e}")))?;
        if n == 0 {
            return Err(NetError::Http(
                "connection closed before headers".to_string(),
            ));
        }
        buf.extend_from_slice(&tmp[..n]);
    }
}

fn find_header_end(buf: &[u8]) -> Option<usize> {
    buf.windows(4).position(|w| w == b"\r\n\r\n")
}

/// Standard Chrome H1 header casing normalization.
/// H2 uses lowercase exclusively, but H1 uses Title-Case.
fn normalize_h1_header_name(name: &str) -> String {
    match name.to_lowercase().as_str() {
        "upgrade-insecure-requests" => "Upgrade-Insecure-Requests".to_string(),
        "user-agent" => "User-Agent".to_string(),
        "accept" => "Accept".to_string(),
        "accept-encoding" => "Accept-Encoding".to_string(),
        "accept-language" => "Accept-Language".to_string(),
        "referer" => "Referer".to_string(),
        "cookie" => "Cookie".to_string(),
        "origin" => "Origin".to_string(),
        "priority" => "Priority".to_string(),
        "content-type" => "Content-Type".to_string(),
        s if s.starts_with("sec-") => {
            // sec-ch-ua -> Sec-Ch-Ua, sec-fetch-site -> Sec-Fetch-Site
            let parts: Vec<String> = s
                .split('-')
                .map(|p| {
                    let mut c = p.chars();
                    match c.next() {
                        None => String::new(),
                        Some(f) => f.to_uppercase().collect::<String>() + c.as_str(),
                    }
                })
                .collect();
            parts.join("-")
        }
        _ => {
            // Default to capitalized first letter of each part
            let parts: Vec<String> = name
                .split('-')
                .map(|p| {
                    let mut c = p.chars();
                    match c.next() {
                        None => String::new(),
                        Some(f) => f.to_uppercase().collect::<String>() + c.as_str(),
                    }
                })
                .collect();
            parts.join("-")
        }
    }
}

async fn read_content_length_body<S>(
    stream: &mut S,
    buffered: &mut Vec<u8>,
    content_length: usize,
) -> Result<Vec<u8>, NetError>
where
    S: AsyncReadExt + Unpin,
{
    if buffered.len() > content_length {
        return Err(NetError::Http(format!(
            "extra buffered bytes after content-length body: expected {content_length}, got {}",
            buffered.len()
        )));
    }

    let mut body = Vec::with_capacity(content_length);
    body.append(buffered);

    while body.len() < content_length {
        let mut tmp = vec![0u8; std::cmp::min(8192, content_length - body.len())];
        let n = stream
            .read(&mut tmp)
            .await
            .map_err(|e| NetError::Http(format!("body read error: {e}")))?;
        if n == 0 {
            return Err(NetError::Http(format!(
                "unexpected EOF in content-length body: expected {content_length}, got {}",
                body.len()
            )));
        }
        body.extend_from_slice(&tmp[..n]);
    }

    Ok(body)
}

async fn read_chunked_body<S>(stream: &mut S, buffered: &mut Vec<u8>) -> Result<Vec<u8>, NetError>
where
    S: AsyncReadExt + Unpin,
{
    let mut decoded = Vec::new();

    loop {
        let size_line = read_crlf_line(stream, buffered, "chunk size").await?;
        let size_str = std::str::from_utf8(&size_line)
            .map_err(|e| NetError::Http(format!("invalid chunk size: {e}")))?;
        let size_str = size_str.split(';').next().unwrap_or(size_str).trim();
        let chunk_size = usize::from_str_radix(size_str, 16)
            .map_err(|e| NetError::Http(format!("invalid chunk size '{size_str}': {e}")))?;

        if chunk_size == 0 {
            // Consume the trailer section and its terminating empty line. A
            // zero-length trailer section is represented by a single CRLF.
            loop {
                let trailer = read_crlf_line(stream, buffered, "chunk trailer").await?;
                if trailer.is_empty() {
                    break;
                }
                if !trailer.contains(&b':') {
                    return Err(NetError::Http("malformed chunk trailer".into()));
                }
            }
            if !buffered.is_empty() {
                return Err(NetError::Http(format!(
                    "extra buffered bytes after chunked body: {}",
                    buffered.len()
                )));
            }
            return Ok(decoded);
        }

        ensure_buffered(stream, buffered, chunk_size + 2, "chunk data").await?;
        if &buffered[chunk_size..chunk_size + 2] != b"\r\n" {
            return Err(NetError::Http(
                "malformed chunked encoding: chunk data missing trailing CRLF".into(),
            ));
        }
        decoded.extend_from_slice(&buffered[..chunk_size]);
        buffered.drain(..chunk_size + 2);
    }
}

async fn read_crlf_line<S>(
    stream: &mut S,
    buffered: &mut Vec<u8>,
    context: &str,
) -> Result<Vec<u8>, NetError>
where
    S: AsyncReadExt + Unpin,
{
    loop {
        if let Some(pos) = buffered.windows(2).position(|w| w == b"\r\n") {
            let line = buffered[..pos].to_vec();
            buffered.drain(..pos + 2);
            return Ok(line);
        }
        let mut tmp = [0u8; 4096];
        let n = stream
            .read(&mut tmp)
            .await
            .map_err(|e| NetError::Http(format!("{context} read error: {e}")))?;
        if n == 0 {
            return Err(NetError::Http(format!("unexpected EOF in {context}")));
        }
        buffered.extend_from_slice(&tmp[..n]);
    }
}

async fn ensure_buffered<S>(
    stream: &mut S,
    buffered: &mut Vec<u8>,
    required: usize,
    context: &str,
) -> Result<(), NetError>
where
    S: AsyncReadExt + Unpin,
{
    while buffered.len() < required {
        let mut tmp = [0u8; 8192];
        let n = stream
            .read(&mut tmp)
            .await
            .map_err(|e| NetError::Http(format!("{context} read error: {e}")))?;
        if n == 0 {
            return Err(NetError::Http(format!("unexpected EOF in {context}")));
        }
        buffered.extend_from_slice(&tmp[..n]);
    }
    Ok(())
}

async fn read_until_close<S>(stream: &mut S, initial: &[u8]) -> Result<Vec<u8>, NetError>
where
    S: AsyncReadExt + Unpin,
{
    let mut body = Vec::from(initial);
    loop {
        let mut tmp = [0u8; 8192];
        let n = stream
            .read(&mut tmp)
            .await
            .map_err(|e| NetError::Http(format!("read error: {e}")))?;
        if n == 0 {
            break;
        }
        body.extend_from_slice(&tmp[..n]);
    }
    Ok(body)
}

#[cfg(test)]
mod tests {
    use tokio::io::AsyncWriteExt;

    use super::*;

    async fn response_from_bytes(bytes: &[u8]) -> Result<RawResponse, NetError> {
        let (mut client, mut server) = tokio::io::duplex(32 * 1024);
        let payload = bytes.to_vec();
        tokio::spawn(async move {
            server.write_all(&payload).await.unwrap();
            server.shutdown().await.unwrap();
        });
        read_response(&mut client).await
    }

    async fn capture_get_request(headers: &[(String, String)]) -> Vec<u8> {
        let (mut client, mut server) = tokio::io::duplex(32 * 1024);
        let server_task = tokio::spawn(async move {
            let mut buf = vec![0u8; 32 * 1024];
            let n = server.read(&mut buf).await.unwrap();
            server
                .write_all(b"HTTP/1.1 204 No Content\r\nContent-Length: 0\r\n\r\n")
                .await
                .unwrap();
            buf.truncate(n);
            buf
        });
        send_get(&mut client, "example.test", "/path", headers)
            .await
            .unwrap();
        server_task.await.unwrap()
    }

    #[tokio::test]
    async fn h1_content_length_response_is_reusable() {
        let response = response_from_bytes(b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\ntest")
            .await
            .unwrap();
        assert_eq!(response.body, b"test");
        assert!(response.connection_reusable);
    }

    #[tokio::test]
    async fn h1_chunked_with_trailers_is_reusable() {
        let response = response_from_bytes(
            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n4\r\nWiki\r\n0\r\nX-Test: yes\r\n\r\n",
        )
        .await
        .unwrap();
        assert_eq!(response.body, b"Wiki");
        assert!(response.connection_reusable);
    }

    #[tokio::test]
    async fn h1_connection_close_is_not_reusable() {
        let response = response_from_bytes(
            b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\nConnection: close\r\n\r\ntest",
        )
        .await
        .unwrap();
        assert!(!response.connection_reusable);
    }

    #[tokio::test]
    async fn h1_close_delimited_response_is_not_reusable() {
        let response = response_from_bytes(b"HTTP/1.1 200 OK\r\n\r\ntest")
            .await
            .unwrap();
        assert_eq!(response.body, b"test");
        assert!(!response.connection_reusable);
    }

    #[tokio::test]
    async fn h1_204_and_304_are_reusable() {
        for raw in [
            b"HTTP/1.1 204 No Content\r\n\r\n".as_slice(),
            b"HTTP/1.1 304 Not Modified\r\n\r\n".as_slice(),
        ] {
            let response = response_from_bytes(raw).await.unwrap();
            assert!(response.body.is_empty());
            assert!(response.connection_reusable);
        }
    }

    #[tokio::test]
    async fn h1_101_is_not_reusable() {
        let response = response_from_bytes(
            b"HTTP/1.1 101 Switching Protocols\r\nConnection: Upgrade\r\nUpgrade: websocket\r\n\r\n",
        )
        .await
        .unwrap();
        assert!(!response.connection_reusable);
    }

    #[tokio::test]
    async fn h1_informational_response_is_consumed_before_final_response() {
        let response = response_from_bytes(
            b"HTTP/1.1 100 Continue\r\n\r\nHTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok",
        )
        .await
        .unwrap();
        assert_eq!(response.status, 200);
        assert_eq!(response.body, b"ok");
        assert!(response.connection_reusable);
    }

    #[tokio::test]
    async fn h1_content_length_shorter_than_declared_is_error() {
        let result = response_from_bytes(b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\ntest").await;
        assert!(result.is_err());
    }

    #[tokio::test]
    async fn h1_content_length_with_extra_buffered_bytes_is_error() {
        let result =
            response_from_bytes(b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\ntestEXTRA").await;
        assert!(result.is_err());
    }

    #[tokio::test]
    async fn h1_chunk_data_without_trailing_crlf_is_error() {
        let result = response_from_bytes(
            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n4\r\nWikiXX0\r\n\r\n",
        )
        .await;
        assert!(result.is_err());
    }

    #[tokio::test]
    async fn h1_chunked_incomplete_trailer_terminator_is_error() {
        let result = response_from_bytes(
            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n4\r\nWiki\r\n0\r\nX-Test: yes\r\n",
        )
        .await;
        assert!(result.is_err());
    }

    #[tokio::test]
    async fn h1_get_wire_bytes_remain_exact() {
        let bytes = capture_get_request(&[
            ("upgrade-insecure-requests".into(), "1".into()),
            ("user-agent".into(), "BrowserOxide-Test".into()),
            ("accept".into(), "text/html".into()),
        ])
        .await;
        assert_eq!(
            bytes,
            b"GET /path HTTP/1.1\r\nHost: example.test\r\nConnection: keep-alive\r\nUpgrade-Insecure-Requests: 1\r\nUser-Agent: BrowserOxide-Test\r\nAccept: text/html\r\n\r\n"
        );
    }
}
