use browser_oxide::host::RouteSessionHandle;
use browser_oxide::stealth::chrome_148_linux;

#[test]
fn route_session_close_is_idempotent() {
    let session = RouteSessionHandle::spawn(chrome_148_linux(), 1).expect("spawn route session");
    session.close().expect("first close");
    session.close().expect("second close");
}

#[test]
fn independent_route_sessions_close_in_non_creation_order() {
    let first = RouteSessionHandle::spawn(chrome_148_linux(), 1).expect("first session");
    let second = RouteSessionHandle::spawn(chrome_148_linux(), 1).expect("second session");
    let third = RouteSessionHandle::spawn(chrome_148_linux(), 1).expect("third session");

    second.close().expect("close second");
    first.close().expect("close first");
    third.close().expect("close third");
}

#[test]
fn route_session_redirect_delegates_errors_through_host_boundary() {
    let session = RouteSessionHandle::spawn(chrome_148_linux(), 1).expect("spawn route session");
    let error = session
        .resolve_redirect("not-a-url", 3)
        .expect_err("invalid URL must be surfaced");
    assert!(error.to_string().contains("engine error"));
    session.close().expect("close route session");
}

#[test]
fn route_session_fetch_delegates_errors_through_host_boundary() {
    let session = RouteSessionHandle::spawn(chrome_148_linux(), 1).expect("spawn route session");
    let error = session
        .fetch("not-a-url", 3)
        .expect_err("invalid URL must be surfaced");
    assert!(error.to_string().contains("engine error"));
    session.close().expect("close route session");
}
