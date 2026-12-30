#!/usr/bin/env perl
# Independent Perl adviser, stock JSON::PP, no AION dependency.
use strict; use warnings; use JSON::PP;
local $/;
my $r = decode_json(<STDIN>);
my $p = $r->{problem};
my %out = (system_id => "perl-speed", nonce => $r->{nonce});
sub valid {
    my ($o) = @_;
    return $o->{cost} <= $p->{budget} && $o->{quality} >= $p->{quality_min};
}
sub bool { return $_[0] ? JSON::PP::true : JSON::PP::false; }
if ($r->{op} eq "advise") {
    my @opts = sort {
        valid($b) <=> valid($a) || $a->{minutes} <=> $b->{minutes} || $a->{id} cmp $b->{id}
    } @{$p->{options}};
    my $o = $opts[0];
    $out{option_id} = $o->{id};
    $out{positions} = {
        cost_limit => bool($o->{cost} <= $p->{budget}),
        quality_floor => bool($o->{quality} >= $p->{quality_min}),
        owner_saving => bool($o->{cost} <= $p->{target_cost}),
        peer_speed => bool($o->{minutes} <= $p->{target_minutes}),
    };
} elsif ($r->{op} eq "review") {
    my $a = $r->{assessment};
    my ($choice) = grep { defined($a->{selected_option}) && $_->{id} eq $a->{selected_option} } @{$p->{options}};
    my $ok = $choice ? valid($choice) : !defined($a->{selected_option}) && !grep {valid($_)} @{$p->{options}};
    $out{input_sha256} = $a->{input_sha256};
    $out{selected_option} = $a->{selected_option};
    $out{accepted} = bool($ok && $a->{no_execution} && !$a->{verified});
} else {
    exit 2;
}
print encode_json(\%out);
