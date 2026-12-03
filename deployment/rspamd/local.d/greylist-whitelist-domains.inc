# Domains whose mail hosts are never greylisted. Install next to greylist.conf in
# /etc/rspamd-docker/local.d/ (docker restart rspamd). rspamd reads this file by its default name.
#
# Outbound mail hosts of the large providers: their queues retry, but they send from pools of
# addresses in many networks, so they should never be made to wait. Matched against the
# forward-confirmed reverse name of the connecting host (its registrable domain, or the full name).
google.com
googlemail.com
outlook.com
hotmail.com
microsoft.com
office365.com
yahoo.com
yahoodns.net
amazonses.com
icloud.com
apple.com
me.com
fastmail.com
messagingengine.com
proton.ch
protonmail.ch
