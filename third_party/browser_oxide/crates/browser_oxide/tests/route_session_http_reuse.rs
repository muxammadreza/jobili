use std::sync::Arc;

use browser_oxide::net::HttpClient;
use browser_oxide::pool::PagePool;
use browser_oxide::stealth::{chrome_148_linux, chrome_148_macos, StealthProfile};
use url::Url;

#[allow(dead_code)]
async fn injected_page_pool_path_compiles(
    pool: &PagePool,
    profile: StealthProfile,
    client: &HttpClient,
) {
    let _ = pool
        .navigate_with_client("https://example.invalid/", profile, client)
        .await;
}

#[tokio::test]
async fn cloned_route_client_reuses_state_while_new_client_is_isolated() {
    let profile = chrome_148_linux();
    let client = HttpClient::new(&profile).unwrap();
    let cloned = client.clone();
    let isolated = HttpClient::new(&profile).unwrap();
    let url = Url::parse("https://route-session.invalid/detail").unwrap();

    client
        .set_cookie_str(&url, "route_session=kept; Path=/")
        .await;

    assert_eq!(
        cloned.cookies_for_url(&url).await.as_deref(),
        Some("route_session=kept")
    );
    assert_eq!(isolated.cookies_for_url(&url).await, None);
    assert!(Arc::ptr_eq(&client.cookies(), &cloned.cookies()));
    assert!(!Arc::ptr_eq(&client.cookies(), &isolated.cookies()));
    assert!(Arc::ptr_eq(
        &client.accept_ch_origins(),
        &cloned.accept_ch_origins()
    ));
    assert!(!Arc::ptr_eq(
        &client.accept_ch_origins(),
        &isolated.accept_ch_origins()
    ));
}

#[tokio::test]
async fn distinct_profile_clients_do_not_share_route_session_state() {
    let linux = HttpClient::new(&chrome_148_linux()).unwrap();
    let macos = HttpClient::new(&chrome_148_macos()).unwrap();
    let url = Url::parse("https://profile-isolation.invalid/detail").unwrap();

    linux
        .set_cookie_str(&url, "profile_cookie=linux; Path=/")
        .await;
    macos
        .set_cookie_str(&url, "profile_cookie=macos; Path=/")
        .await;

    assert_eq!(
        linux.cookies_for_url(&url).await.as_deref(),
        Some("profile_cookie=linux")
    );
    assert_eq!(
        macos.cookies_for_url(&url).await.as_deref(),
        Some("profile_cookie=macos")
    );
    assert!(!Arc::ptr_eq(&linux.cookies(), &macos.cookies()));
    assert!(!Arc::ptr_eq(
        &linux.accept_ch_origins(),
        &macos.accept_ch_origins()
    ));
}
