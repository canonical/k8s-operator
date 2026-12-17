# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Literals for the charm."""

from pathlib import Path

import config.option as option

# Snap
SNAP_NAME = "k8s"
SNAP_DATASTORE_TYPE_ETCD = "etcd"
SNAP_DATASTORE_TYPE_EXTERNAL = "external"

# Logging
VALID_LOG_LEVELS = ["info", "debug", "warning", "error", "critical"]

# Charm
SNAP_COMMON = "/var/snap/k8s/common"
SERVICE_ARGS = Path(SNAP_COMMON) / "args"
CONTAINERD_ARGS_PATH = SERVICE_ARGS / "containerd"
K8SD_ARGS_PATH = SERVICE_ARGS / "k8sd"
KUBE_APISERVER_ARGS_PATH = SERVICE_ARGS / "kube-apiserver"
KUBE_CONTROLLER_MANAGER_ARGS_PATH = SERVICE_ARGS / "kube-controller-manager"
KUBE_PROXY_ARGS_PATH = SERVICE_ARGS / "kube-proxy"
KUBE_SCHEDULER_ARGS_PATH = SERVICE_ARGS / "kube-scheduler"
KUBELET_ARGS_PATH = SERVICE_ARGS / "kubelet"
ETCD_ARGS_PATH = SERVICE_ARGS / "etcd"
# SystemD Args
SNAP_SYSD_ARGS_FILE = "00-snap-managed"
CHARM_SYSD_ARGS_FILE = "01-charm-managed"
KUBE_APISERVER_SYSD_PATH = SERVICE_ARGS / "kube-apiserver.args.d"
KUBE_CONTROLLER_MANAGER_SYSD_PATH = SERVICE_ARGS / "kube-controller-manager.args.d"
KUBE_PROXY_SYSD_PATH = SERVICE_ARGS / "kube-proxy.args.d"
KUBE_SCHEDULER_SYSD_PATH = SERVICE_ARGS / "kube-scheduler.args.d"
KUBELET_SYSD_PATH = SERVICE_ARGS / "kubelet.args.d"
ETCD_SYSD_PATH = SERVICE_ARGS / "etcd.args.d"
CONTAINERD_SERVICE_NAME = "snap.k8s.containerd.service"
CONTAINERD_HTTP_PROXY = Path(f"/etc/systemd/system/{CONTAINERD_SERVICE_NAME}.d/http-proxy.conf")
ETC_KUBERNETES = Path("/etc/kubernetes")
PKI_DIR = ETC_KUBERNETES / "pki"
APISERVER_CERT = PKI_DIR / "apiserver.crt"
KUBECONFIG = Path.home() / ".kube/config"
KUBECTL_PATH = Path("/snap/k8s/current/bin/kubectl")
K8SD_SNAP_SOCKET = f"{SNAP_COMMON}/var/lib/k8sd/state/control.socket"
K8SD_PORT = 6400
DATASTORE_TYPE_ETCD = "managed-etcd"
DATASTORE_TYPE_EXTERNAL = "etcd"
SUPPORTED_DATASTORES = [DATASTORE_TYPE_ETCD, DATASTORE_TYPE_EXTERNAL]
EXTERNAL_LOAD_BALANCER_REQUEST_NAME = "api-server-external"
EXTERNAL_LOAD_BALANCER_RESPONSE_NAME = EXTERNAL_LOAD_BALANCER_REQUEST_NAME
EXTERNAL_LOAD_BALANCER_PORT = 443
APISERVER_PORT = 6443

DATASTORE_NAME_MAPPING = {
    None: None,
    DATASTORE_TYPE_EXTERNAL: SNAP_DATASTORE_TYPE_EXTERNAL,
    DATASTORE_TYPE_ETCD: SNAP_DATASTORE_TYPE_ETCD,
}

# Control-Plane Options
BOOTSTRAP_DATASTORE = option.StrOption("bootstrap-datastore")
BOOTSTRAP_CERTIFICATES = option.StrOption("bootstrap-certificates")
BOOTSTRAP_POD_CIDR = option.StrOption("bootstrap-pod-cidr")
BOOTSTRAP_SERVICE_CIDR = option.StrOption("bootstrap-service-cidr")
DNS_ENABLED = option.BoolOption("dns-enabled")
DNS_CLUSTER_DOMAIN = option.StrOption("dns-cluster-domain")
DNS_SERVICE_IP = option.StrOption("dns-service-ip")
DNS_UPSTREAM_NAMESERVERS = option.StrOption("dns-upstream-nameservers")
GATEWAY_ENABLED = option.BoolOption("gateway-enabled")
INGRESS_ENABLED = option.BoolOption("ingress-enabled")
INGRESS_ENABLE_PROXY_PROTOCOL = option.BoolOption("ingress-enable-proxy-protocol")
LOAD_BALANCER_ENABLED = option.BoolOption("load-balancer-enabled")
LOAD_BALANCER_CIDRS = option.StrOption("load-balancer-cidrs")
LOAD_BALANCER_L2_MODE = option.BoolOption("load-balancer-l2-mode")
LOAD_BALANCER_L2_INTERFACES = option.StrOption("load-balancer-l2-interfaces")
LOAD_BALANCER_BGP_MODE = option.BoolOption("load-balancer-bgp-mode")
LOAD_BALANCER_BGP_LOCAL_ASN = option.IntOption("load-balancer-bgp-local-asn")
LOAD_BALANCER_BGP_PEER_ADDRESS = option.StrOption("load-balancer-bgp-peer-address")
LOAD_BALANCER_BGP_PEER_ASN = option.IntOption("load-balancer-bgp-peer-asn")
LOAD_BALANCER_BGP_PEER_PORT = option.IntOption("load-balancer-bgp-peer-port")
LOCAL_STORAGE_ENABLED = option.BoolOption("local-storage-enabled")
LOCAL_STORAGE_LOCAL_PATH = option.StrOption("local-storage-local-path")
LOCAL_STORAGE_RECLAIM_POLICY = option.StrOption("local-storage-reclaim-policy")
NETWORK_ENABLED = option.BoolOption("network-enabled")
METRICS_SERVER_ENABLED = option.BoolOption("metrics-server-enabled")
KUBE_PROXY_ENABLED = option.StrOption("kube-proxy-enabled")
KUBE_PROXY_ENABLED_TRUE = "true"
KUBE_PROXY_ENABLED_FALSE = "false"
KUBE_PROXY_ENABLED_AUTO = "auto"
KUBE_PROXY_ENABLED_VALID_VALUES = [
    KUBE_PROXY_ENABLED_TRUE,
    KUBE_PROXY_ENABLED_FALSE,
    KUBE_PROXY_ENABLED_AUTO,
]

# Worker and Control Plane Options
BOOTSTRAP_NODE_TAINTS = option.StrOption("bootstrap-node-taints")
NODE_LABELS = option.StrOption("node-labels")

# Features
SUPPORT_SNAP_INSTALLATION_OVERRIDE = True
SNAP_RESOURCE_NAME = "snap-installation"

# Relations
CERTIFICATES_RELATION = "certificates"
ETCD_CERTIFICATES_RELATION = "etcd-certificates"
CLUSTER_RELATION = "cluster"
CLUSTER_WORKER_RELATION = "k8s-cluster"
CONTAINERD_RELATION = "containerd"
COS_TOKENS_RELATION = "cos-tokens"
COS_TOKENS_WORKER_RELATION = "cos-worker-tokens"
COS_RELATION = "cos-agent"
ETCD_RELATION = "etcd"
CHARMED_ETCD_RELATION = "etcd-client"
UPGRADE_RELATION = "upgrade"
EXTERNAL_LOAD_BALANCER_RELATION = "external-load-balancer"

# Cluster Relation Keys
CLUSTER_CERTIFICATES_KUBELET_FORMATTER_KEY = "certs-kubelet-formatter"
CLUSTER_CERTIFICATES_DOMAIN_NAME_KEY = "certs-domain-name"
CLUSTER_CLUSTER_NAME = "cluster-name"
CLUSTER_JOINED = "joined"
CLUSTER_NODE_NAME = "node-name"
CLUSTER_SECRET_ID = "{0}-secret-id"  # noqa: S105
CLUSTER_TOKEN_FAILURE = "token-failure"  # noqa: S105
CLUSTER_NODE_REMOVAL = "{0}-node-removal"
# k8sd keeps the Kubernetes node object on removal when this cluster annotation is set
ANNOTATION_SKIP_CLEANUP_KUBERNETES_NODE = (
    "k8sd/v1alpha/lifecycle/skip-cleanup-kubernetes-node-on-remove"
)

# Certificates
APISERVER_CN_FORMATTER_CONFIG_KEY = "external-certs-apiserver-common-name-format"
KUBELET_CN_FORMATTER_CONFIG_KEY = "external-certs-kubelet-common-name-format"
COMMON_NAME_CONFIG_KEY = "external-certs-domain-name"
MAX_COMMON_NAME_SIZE = 64
DEFAULT_CERTIFICATE_PROVIDER = "snap-managed"
SUPPORTED_CERTIFICATES = [DEFAULT_CERTIFICATE_PROVIDER]

APISERVER_CSR_KEY = "apiserver"
KUBELET_CSR_KEY = "kubelet"

WORKER_CERTIFICATES = ["kubelet", "kubelet-client", "proxy"]
CONTROL_PLANE_CERTIFICATES = [
    "apiserver",
    "front-proxy-client",
    "admin",
    "controller",
    "scheduler",
] + WORKER_CERTIFICATES
LEADER_CONTROL_PLANE_CERTIFICATES = ["apiserver-kubelet-client"] + CONTROL_PLANE_CERTIFICATES


# Kubernetes services
K8S_COMMON_SERVICES = [
    "containerd",
    "kubelet",
    "kube-proxy",
    "k8sd",
]

MANAGED_ETCD_SERVICE = "etcd"

K8S_CONTROL_PLANE_SERVICES = [
    "kube-apiserver",
    MANAGED_ETCD_SERVICE,
    "kube-controller-manager",
    "kube-scheduler",
    *K8S_COMMON_SERVICES,
]

K8S_WORKER_SERVICES = [
    "k8s-apiserver-proxy",
    *K8S_COMMON_SERVICES,
]

# etcd
ETCD_LISTEN_METRICS_URLS_ARG = "--listen-metrics-urls"
ETCD_DEFAULT_METRICS_URL = "http://localhost:2381"

# Upgrade
DEPENDENCIES = {
    # NOTE: Update the dependencies for the k8s-charm before releasing.
    "k8s_charm": {
        "dependencies": {"k8s-worker": ">2"},
        "name": "k8s",
        "upgrade_supported": ">=1",
        "version": "2",
    },
    # NOTE: Update the dependencies for the k8s-service before releasing.
    "k8s_service": {
        "dependencies": {"k8s-worker": "^1.34, < 1.38"},
        "name": "k8s",
        "upgrade_supported": "^1.36, < 1.38",
        "version": "1.37.0",
    },
}

# CHARMED_ETCD_RELATION_KEYS
CHARMED_ETCD_URIS = "uris"
CHARMED_ETCD_TLS_CA = "tls-ca"
