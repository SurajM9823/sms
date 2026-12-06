import os

bind = '127.0.0.1:8010'
workers = int(os.getenv('WEB_CONCURRENCY', '2'))
timeout = 60
graceful_timeout = 30
accesslog = '-'
errorlog = '-'
capture_output = True
forwarded_allow_ips = '127.0.0.1'
