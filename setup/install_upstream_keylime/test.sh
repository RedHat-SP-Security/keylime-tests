#!/bin/bash
# vim: dict+=/usr/share/beakerlib/dictionary.vim cpt=.,w,b,u,t,i,k
. /usr/share/beakerlib/beakerlib.sh || exit 1

[ "$INSTALL_SERVICE_FILES" == "0" -o "$INSTALL_SERVICE_FILES" == "false" ] && INSTALL_SERVICE_FILES=false || INSTALL_SERVICE_FILES=true

[ -n "${KEYLIME_UPSTREAM_URL}" ] || KEYLIME_UPSTREAM_URL="https://github.com/keylime/keylime.git"
[ -n "${KEYLIME_UPSTREAM_BRANCH}" ] || KEYLIME_UPSTREAM_BRANCH="master"

rlJournalStart

    rlPhaseStartTest "Install keylime and its dependencies"
        # remove all install keylime packages
        rlRun "yum remove -y --noautoremove python3-keylime\* keylime\*"
        # build and install keylime-99 dummy RPM
        rlRun -s "rpmbuild -bb keylime.spec"
        RPMPKG=$( awk '/Wrote:/ { print $2 }' $rlRun_LOG )
        # replace installed keylime with our newly built dummy package
        rlRun "rpm -Uvh --nosignature $RPMPKG"
        EXTRA_PKGS="python3-lark-parser python3-packaging"
        # for RHEL8 and CentOS Stream8 configure Sergio's copr repo providing necessary dependencies
        if rlIsRHEL 8 || rlIsCentOS 8; then
            rlRun 'cat > /etc/yum.repos.d/keylime.repo <<_EOF
[copr:copr.fedorainfracloud.org:scorreia:keylime]
name=Copr repo for keylime owned by scorreia
baseurl=https://download.copr.fedorainfracloud.org/results/scorreia/keylime/centos-stream-\$releasever-\$basearch/
type=rpm-md
skip_if_unavailable=True
gpgcheck=1
gpgkey=https://download.copr.fedorainfracloud.org/results/scorreia/keylime/pubkey.gpg
repo_gpgcheck=0
enabled=1
enabled_metadata=1
priority=999
_EOF'
            EXTRA_PKGS="python3-pip"
            rlIsRHEL '<10' && EXTRA_DNF_ARGS="--enablerepo epel" || EXTRA_DNF_ARGS=""
            EXTRA_PIP_PKGS="packaging lark-parser typing_extensions"
        elif rlIsRHEL 9 || rlIsCentOS 9; then
            EXTRA_PKGS+=" python3-typing-extensions"
        elif rlIsFedora 36; then
            EXTRA_PKGS+=" python3-pip"
            EXTRA_PIP_PKGS="typing_extensions"
        fi
        rlRun "yum -y install git-core libselinux-python3 patch procps-ng python3-alembic python3-cryptography python3-gpg python3-jinja2 python3-jsonschema python3-jwcrypto python3-pip python3-psutil python3-pyasn1 python3-pyasn1-modules python3-pyyaml python3-requests python3-setuptools python3-sqlalchemy python3-tornado tpm2-abrmd tpm2-tss tpm2-tools ${EXTRA_PKGS} ${EXTRA_DNF_ARGS}"
        if [ -z "$KEYLIME_TEST_DISABLE_REVOCATION" ] && rlIsFedora; then
            rlRun "yum -y install python3-zmq"
        fi
        # need to install few more pgs from pip
        if [ -n "$EXTRA_PIP_PKGS" ]; then
            rlRun "pip3 install $EXTRA_PIP_PKGS"
        fi
        if [ -d /var/tmp/keylime_sources ]; then
            rlLogInfo "Installing keylime from /var/tmp/keylime_sources"
        else
            rlLogInfo "Installing keylime from cloned upstream repo"
            rlRun "git clone -b ${KEYLIME_UPSTREAM_BRANCH} ${KEYLIME_UPSTREAM_URL} /var/tmp/keylime_sources"
        fi
        rlRun "pushd /var/tmp/keylime_sources"
        # print more details about the code we are going to use
        rlLogInfo "Getting more details about the Packit environment"
        env | grep "PACKIT_"
        rlLogInfo "Getting more details about the code we are going to use"
        if [ -d .git ]; then
            git config --get remote.origin.url
            git status
            git log -n 10 --oneline
        fi
        # remove previously created build directory if exists
        rlRun "rm -rf build"
        [ -d /usr/local/lib/python*/site-packages/keylime-*/keylime/migrations ] && rlRun "rm -rf /usr/local/lib/python*/site-packages/keylime-*/keylime/migrations"
        [ -d /etc/keylime ] && rlRun "mv /etc/keylime /etc/keylime.backup$$" && "rm -rf /etc/keylime"
        rlRun "mkdir -p /etc/keylime && chmod 700 /etc/keylime"
        rlRun "python3 setup.py install"

        # create directory structure in /etc/keylime and copy config files there
        for comp in "verifier" "tenant" "registrar" "ca" "logging"; do
            rlRun "mkdir -p /etc/keylime/$comp.conf.d"
            rlRun "cp -n config/$comp.conf /etc/keylime/"
        done

        # install scripts, templates and tpm_cert_store to /usr/share/keylime
        rlRun "mkdir -p /usr/share/keylime"
        for RES in scripts templates tpm_cert_store; do
            rlRun "cp -r $RES /usr/share/keylime/"
        done

        # install manpages - convert from .rst to man format
        rlRun "yum install -y python3-docutils python3-pip" 0 "Install rst2man tool and pip"
        rlRun "pip3 install pygments"
        rlRun "mkdir -p /usr/share/man/man1 /usr/share/man/man8"
        rlRun "rst2man docs/man/keylime_tenant.1.rst /usr/share/man/man1/keylime_tenant.1"
        rlRun "rst2man docs/man/keylime-policy.1.rst /usr/share/man/man1/keylime-policy.1"
        rlRun "rst2man docs/man/keylime_verifier.8.rst /usr/share/man/man8/keylime_verifier.8"
        rlRun "rst2man docs/man/keylime_registrar.8.rst /usr/share/man/man8/keylime_registrar.8"

        if $INSTALL_SERVICE_FILES; then
            rlRun "cd services; bash installer.sh"
            rlRun "systemctl daemon-reload"
        fi

        rlRun "usermod -a -G tss keylime"
        # fix conf file ownership
        rlRun "chown -R keylime:keylime /etc/keylime"
        rlRun "find /etc/keylime -type f -exec chmod 400 {} \;"
        rlRun "find /etc/keylime -type d -exec chmod 500 {} \;"
        ls -lR /etc/keylime

        rlRun "popd"
    rlPhaseEnd

    rlPhaseStartTest "Test installed binaries"
        rlRun "keylime_tenant --help"
    rlPhaseEnd

rlJournalEnd
