<?php

require __DIR__ . '/../vendor/autoload.php';

$got = Sample\Title::plural('library');
if ($got !== 'libraries') {
    fwrite(STDERR, "FAIL: expected libraries, got $got\n");
    exit(1);
}
$built = __DIR__ . '/../dist/index.txt';
if (!is_file($built) || trim(file_get_contents($built)) !== 'hello-land') {
    fwrite(STDERR, "FAIL: dist/index.txt is missing or wrong; the build step did not run\n");
    exit(1);
}
echo "web-app: PASS\n";
