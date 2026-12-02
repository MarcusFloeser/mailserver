# Mail wurde aus Junk heraus verschoben -> rspamd lernt "kein Spam"
# (außer sie landet im Papierkorb)
require ["vnd.dovecot.pipe", "copy", "imapsieve", "environment", "variables"];

if environment :matches "imap.mailbox" "*" {
    set "mailbox" "${1}";
}
if string "${mailbox}" "Trash" {
    stop;
}
if environment :matches "imap.user" "*" {
    set "username" "${1}";
}
pipe :copy "rspamd-learn.sh" ["ham", "${username}"];
