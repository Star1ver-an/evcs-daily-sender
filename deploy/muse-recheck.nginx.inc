# Optional, separate credential. Include only after explicit authorization.
location = /evcs-receipts/v1/recheck {
    if ($request_method != POST) { return 405; }
    if ($args != "") { return 400; }
    if ($http_origin != "") { return 403; }
    if ($http_cookie != "") { return 403; }
    client_max_body_size 2;
    proxy_pass_request_headers off;
    proxy_http_version 1.1;
    proxy_set_header Host 127.0.0.1:6189;
    proxy_set_header Connection close;
    proxy_set_header Content-Type application/json;
    proxy_set_header Authorization $http_authorization;
    proxy_cache off;
    proxy_next_upstream off;
    proxy_read_timeout 130s;
    proxy_pass http://127.0.0.1:6189/v1/recheck;
}
