Name                                                       Monthly Qty  Unit            Unit price    Monthly cost

Project: main
aws_instance.probe
├─ Instance usage (Linux/UNIX, on-demand, t3.nano)                 730  hours               0.0068           $4.96
├─ CPU credits                                                       0  vCPU-hours            0.05           $0.00
└─ root_block_device
   └─ Storage (general purpose SSD, gp3)                             8  GB                   0.096           $0.77
aws_dynamodb_table.tracer
├─ Write request unit (WRU)                               Monthly cost depends on usage: $0.000000715 per WRUs
├─ Read request unit (RRU)                                Monthly cost depends on usage: $0.0000001425 per RRUs
├─ Data storage                                           Monthly cost depends on usage: $0.285 per GB
├─ On-demand backup storage                               Monthly cost depends on usage: $0.114 per GB
├─ Table data restored                                    Monthly cost depends on usage: $0.171 per GB
└─ Streams read request unit (sRRU)                       Monthly cost depends on usage: $0.000000228 per sRRUs
aws_sns_topic.events
├─ API requests (over 1M)                                 Monthly cost depends on usage: $0.5 per 1M requests
├─ HTTP/HTTPS notifications (over 100k)                   Monthly cost depends on usage: $0.06 per 100k notifications
├─ Email/Email-JSON notifications (over 1k)               Monthly cost depends on usage: $2 per 100k notifications
├─ Kinesis Firehose notifications                         Monthly cost depends on usage: $0.258 per 1M notifications
├─ Mobile Push notifications                              Monthly cost depends on usage: $0.5 per 1M notifications
├─ MacOS notifications                                    Monthly cost depends on usage: $0.5 per 1M notifications
└─ SMS notifications (over 100)                           not found
aws_sqs_queue.dlq
└─ Requests                                               Monthly cost depends on usage: $0.4 per 1M requests
aws_sqs_queue.main
└─ Requests                                               Monthly cost depends on usage: $0.4 per 1M requests
PROJECT TOTAL                                                                                                $5.73
OVERALL TOTAL                                                                                                $5.73