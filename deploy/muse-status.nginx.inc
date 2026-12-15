# Include only in an approved HTTPS virtual host. Keep its access rules.
# Send fixed paths only. There is deliberately no generic forwarding route.
location = /evcs-receipts/v1/status {
    if ($request_method != GET) { return 405; }
    if ($args != "") { return 400; }
    if ($http_origin != "") { return 403; }
    if ($http_cookie != "") { return 403; }
    proxy_pass_request_headers off;
    proxy_http_version 1.1;
    proxy_set_header Host 127.0.0.1:6189;
    proxy_set_header Connection close;
    proxy_set_header Authorization $http_authorization;
    proxy_cache off;
    proxy_next_upstream off;
    proxy_pass http://127.0.0.1:6189/v1/status;
}
