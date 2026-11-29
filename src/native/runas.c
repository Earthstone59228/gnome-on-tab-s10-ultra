/* runas UID GID cmd args... : drop to UID/GID (plus the shell supplementary groups) then exec cmd. Needs root. */
#include <stdlib.h>
#include <unistd.h>
#include <grp.h>
int main(int argc, char **argv) {
	if (argc < 4) return 2;
	uid_t uid = (uid_t)atoi(argv[1]);
	gid_t gid = (gid_t)atoi(argv[2]);
	gid_t groups[1] = {gid};
	if (setgroups(1, groups) || setgid(gid) || setuid(uid)) return 3;
	execv(argv[3], argv + 3);
	return 127;
}
