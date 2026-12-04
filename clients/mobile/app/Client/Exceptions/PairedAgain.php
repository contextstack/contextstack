<?php

namespace App\Client\Exceptions;

use RuntimeException;

/**
 * Nothing was sent: this device was paired again since the screen was opened. What it holds was read, and its keys
 * were made, under the earlier pairing, so none of it is sent under the new one.
 */
class PairedAgain extends RuntimeException
{
    public function __construct()
    {
        parent::__construct('This device was paired again since this was opened. Nothing was sent: open it again to see it as the new pairing does.');
    }
}
