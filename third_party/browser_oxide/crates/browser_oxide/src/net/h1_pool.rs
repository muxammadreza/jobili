//! Managed HTTP/1.1 connection pools.
//!
//! Pools are scoped to one [`HttpClient`](super::HttpClient) and one origin.
//! The actual transport connector is injected so the pool cannot diverge from
//! BrowserOxide's existing TCP/proxy/TLS path.

use std::collections::HashMap;
use std::sync::{Arc, Mutex};
use std::time::Duration;

use async_trait::async_trait;
use bb8::{ManageConnection, Pool};

use crate::net::error::NetError;

pub(crate) type H1TlsStream = tokio_boring2::SslStream<tokio::net::TcpStream>;

#[derive(Debug, Clone, PartialEq, Eq, Hash)]
pub(crate) struct H1Origin {
    pub(crate) host: String,
    pub(crate) port: u16,
}

impl H1Origin {
    pub(crate) fn new(host: &str, port: u16) -> Self {
        Self {
            host: host.to_string(),
            port,
        }
    }
}

pub(crate) enum H1ConnectOutcome {
    Http1(H1TlsStream),
    ProtocolChangedToH2,
}

pub(crate) struct H1Connection {
    pub(crate) stream: Option<H1TlsStream>,
    pub(crate) broken: bool,
    pub(crate) requests_served: u64,
    pub(crate) protocol_changed_to_h2: bool,
    pub(crate) connect_error: Option<NetError>,
}

impl H1Connection {
    pub(crate) fn new(stream: H1TlsStream) -> Self {
        Self {
            stream: Some(stream),
            broken: false,
            requests_served: 0,
            protocol_changed_to_h2: false,
            connect_error: None,
        }
    }

    fn protocol_changed_to_h2() -> Self {
        Self {
            stream: None,
            broken: false,
            requests_served: 0,
            protocol_changed_to_h2: true,
            connect_error: None,
        }
    }

    fn connect_error(error: NetError) -> Self {
        Self {
            stream: None,
            broken: false,
            requests_served: 0,
            protocol_changed_to_h2: false,
            connect_error: Some(error),
        }
    }

    pub(crate) fn stream_mut(&mut self) -> Result<&mut H1TlsStream, NetError> {
        self.stream
            .as_mut()
            .ok_or_else(|| NetError::Http("h1 pooled connection has no transport stream".into()))
    }
}

#[async_trait]
pub(crate) trait H1Connector: Send + Sync + 'static {
    async fn connect(&self, origin: &H1Origin) -> Result<H1ConnectOutcome, NetError>;
}

#[derive(Clone)]
pub(crate) struct H1ConnectionManager {
    origin: H1Origin,
    connector: Arc<dyn H1Connector>,
}

impl H1ConnectionManager {
    fn new(origin: H1Origin, connector: Arc<dyn H1Connector>) -> Self {
        Self { origin, connector }
    }
}

impl ManageConnection for H1ConnectionManager {
    type Connection = H1Connection;
    type Error = NetError;

    async fn connect(&self) -> Result<Self::Connection, Self::Error> {
        Ok(match self.connector.connect(&self.origin).await {
            Ok(H1ConnectOutcome::Http1(stream)) => H1Connection::new(stream),
            Ok(H1ConnectOutcome::ProtocolChangedToH2) => H1Connection::protocol_changed_to_h2(),
            Err(error) => H1Connection::connect_error(error),
        })
    }

    async fn is_valid(&self, _conn: &mut Self::Connection) -> Result<(), Self::Error> {
        Ok(())
    }

    fn has_broken(&self, conn: &mut Self::Connection) -> bool {
        conn.broken
    }
}

pub(crate) type H1Pool = Pool<H1ConnectionManager>;

#[derive(Clone)]
pub(crate) struct H1PoolRegistry {
    pools: Arc<Mutex<HashMap<H1Origin, H1Pool>>>,
    connector: Arc<dyn H1Connector>,
}

impl H1PoolRegistry {
    pub(crate) fn new(connector: Arc<dyn H1Connector>) -> Self {
        Self {
            pools: Arc::new(Mutex::new(HashMap::new())),
            connector,
        }
    }

    pub(crate) fn pool_for(&self, origin: &H1Origin) -> Result<H1Pool, NetError> {
        let mut pools = self
            .pools
            .lock()
            .map_err(|_| NetError::Http("h1 pool registry lock poisoned".into()))?;
        Ok(pools
            .entry(origin.clone())
            .or_insert_with(|| {
                build_pool(H1ConnectionManager::new(
                    origin.clone(),
                    self.connector.clone(),
                ))
            })
            .clone())
    }

    pub(crate) async fn add_negotiated(
        &self,
        origin: &H1Origin,
        stream: H1TlsStream,
    ) -> Result<(), NetError> {
        let pool = self.pool_for(origin)?;
        pool.add(H1Connection::new(stream))
            .map_err(|_| NetError::Http("h1 pool rejected negotiated connection".into()))
    }

    pub(crate) async fn checkout(
        &self,
        origin: &H1Origin,
    ) -> Result<bb8::PooledConnection<'static, H1ConnectionManager>, NetError> {
        self.pool_for(origin)?
            .get_owned()
            .await
            .map_err(|error| match error {
                bb8::RunError::User(error) => error,
                bb8::RunError::TimedOut => {
                    NetError::Http("timed out waiting for h1 pooled connection".into())
                }
            })
    }

    pub(crate) fn remove(&self, origin: &H1Origin) -> Result<(), NetError> {
        self.pools
            .lock()
            .map_err(|_| NetError::Http("h1 pool registry lock poisoned".into()))?
            .remove(origin);
        Ok(())
    }

    /// Forget every origin's pool. Idle connections close when their pool is
    /// dropped; a pool still referenced by an in-flight dial or lease is
    /// released when that finishes, and is never handed out again.
    pub(crate) fn clear(&self) {
        self.pools
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
            .clear();
    }
}

fn build_pool(manager: H1ConnectionManager) -> H1Pool {
    Pool::builder()
        .max_size(6)
        .min_idle(None)
        .idle_timeout(Some(Duration::from_secs(60)))
        .max_lifetime(None)
        .test_on_check_out(false)
        .retry_connection(false)
        .build_unchecked(manager)
}

#[cfg(test)]
mod tests {
    use std::convert::Infallible;
    use std::sync::atomic::{AtomicUsize, Ordering};
    use std::sync::Arc;
    use std::time::Duration;

    use bb8::{ManageConnection, Pool};

    #[derive(Clone)]
    struct FakeManager {
        next: Arc<AtomicUsize>,
    }

    impl ManageConnection for FakeManager {
        type Connection = usize;
        type Error = Infallible;

        async fn connect(&self) -> Result<Self::Connection, Self::Error> {
            Ok(self.next.fetch_add(1, Ordering::Relaxed))
        }

        async fn is_valid(&self, _conn: &mut Self::Connection) -> Result<(), Self::Error> {
            Ok(())
        }

        fn has_broken(&self, _conn: &mut Self::Connection) -> bool {
            false
        }
    }

    async fn test_pool(max_size: u32) -> Pool<FakeManager> {
        Pool::builder()
            .max_size(max_size)
            .min_idle(None)
            .idle_timeout(Some(Duration::from_secs(60)))
            .max_lifetime(None)
            .test_on_check_out(false)
            .build(FakeManager {
                next: Arc::new(AtomicUsize::new(0)),
            })
            .await
            .unwrap()
    }

    #[tokio::test]
    async fn h1_pool_caps_one_origin_at_six_connections() {
        let pool = test_pool(6).await;
        let mut held = Vec::new();
        for _ in 0..6 {
            held.push(pool.get_owned().await.unwrap());
        }
        let seventh = tokio::time::timeout(Duration::from_millis(25), pool.get_owned()).await;
        assert!(seventh.is_err());
    }
}
