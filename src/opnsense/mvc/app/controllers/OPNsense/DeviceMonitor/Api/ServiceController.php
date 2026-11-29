<?php

// Předpony: arr = pole, i = celé číslo, o = objekt, s = řetězec.
// Historie: 2.4.24 – ukončení probíhajícího poslechu mDNS.
// 2.4.22 – ověření délky poslechu mDNS.
// 2.4.21 – spuštění poslechu na pozadí a průběžné výsledky.
// 2.4.18 – ruční poslech mDNS pro vybraný rozsah.
// 2.4.14 – kontrola PID a práv pro ovládání služby.
// 2.3.7 – sjednocení typových předpon proměnných.

namespace OPNsense\DeviceMonitor\Api;

use OPNsense\Base\ApiControllerBase;
use OPNsense\Core\Backend;

class ServiceController extends ApiControllerBase
{
    /**
     * Spuštění manuálního skenu
     */
    public function scanAction()
    {
        if ($this->request->isPost()) {
            $this->throwReadOnly();
            $oBackend = new Backend();
            $sResponse = $oBackend->configdRun("devicemonitor scan");
            return ['result' => 'ok', 'output' => $sResponse];
        }
        
        return ['result' => 'failed'];
    }

    /** Vstup: rozsah a identifikátor v POST. Výstup: identifikátor spuštěného poslechu. */
    public function mdnsAction()
    {
        if (!$this->request->isPost()) {
            return ['result' => 'failed'];
        }
        $this->throwReadOnly();

        $sScope = $this->request->getPost('scope', 'string', '');
        $sTarget = $this->request->getPost('target', 'string', '');
        $sDuration = $this->request->getPost('duration', 'string', '180');
        if (!is_string($sScope) || !is_string($sTarget) || !in_array($sDuration, ['25', '60', '180'], true)) {
            return ['result' => 'failed'];
        }
        switch ($sScope) {
            case 'device':
                if (!preg_match('/^(?:[0-9a-f]{2}:){5}[0-9a-f]{2}$/iD', $sTarget)) {
                    return ['result' => 'failed'];
                }
                break;
            case 'vlan':
                if (!preg_match('/^[A-Z0-9_.:-]{1,64}$/iD', $sTarget)) {
                    return ['result' => 'failed'];
                }
                break;
            case 'all':
                $sTarget = '-';
                break;
            default:
                return ['result' => 'failed'];
        }

        $sJob = bin2hex(random_bytes(16));
        $oBackend = new Backend();
        $sResponse = $oBackend->configdpRun('devicemonitor mdns', [$sJob, $sScope, $sTarget, $sDuration], true, 5);
        return trim($sResponse) !== '' ? ['result' => 'started', 'job' => $sJob, 'duration' => (int)$sDuration] : ['result' => 'failed'];
    }

    /** Vstup: identifikátor poslechu v POST. Výstup: průběžný nebo finální výsledek. */
    public function mdnsprogressAction()
    {
        return $this->requestMdnsJob('mdnsprogress');
    }

    /** Vstup: identifikátor poslechu v POST. Výstup: potvrzení požadavku na ukončení. */
    public function mdnsstopAction()
    {
        return $this->requestMdnsJob('mdnsstop');
    }

    /** Předá požadavek na stav nebo zastavení konkrétního poslechu do configd. */
    private function requestMdnsJob(string $sAction): array
    {
        if (!$this->request->isPost()) {
            return ['result' => 'failed'];
        }
        $this->throwReadOnly();
        $sJob = $this->request->getPost('job', 'string', '');
        if (!is_string($sJob) || !preg_match('/^[0-9a-f]{32}$/D', $sJob)) {
            return ['result' => 'failed'];
        }
        $oBackend = new Backend();
        $sResponse = $oBackend->configdpRun('devicemonitor ' . $sAction, [$sJob], false, 3);
        $arrResult = json_decode($sResponse, true);
        return is_array($arrResult) ? $arrResult : ['result' => 'failed'];
    }

    /**
     * Status daemona
     */
    public function statusAction()
    {
        $oModel = new \OPNsense\DeviceMonitor\DeviceMonitor();
        $sPidFile = $oModel->getPidFilePath();
        
        if (file_exists($sPidFile)) {
            $sPid = trim(file_get_contents($sPidFile));
            
            if (!preg_match('/^[1-9][0-9]{0,9}$/D', $sPid)) {
                return ['result' => 'stopped', 'message' => 'Invalid daemon PID'];
            }
            exec('/bin/ps -p ' . escapeshellarg($sPid), $arrCommandOutput, $iExitCode);
            
            if ($iExitCode === 0) {
                return [
                    'result' => 'running',
                    'pid' => $sPid,
                    'message' => 'Daemon is running'
                ];
            } else {
                return [
                    'result' => 'stopped',
                    'message' => 'Daemon is not running (stale pidfile)'
                ];
            }
        } else {
            return [
                'result' => 'stopped',
                'message' => 'Daemon is not running'
            ];
        }
    }

    /**
     * Start daemona
     */
    public function startAction()
    {
        if ($this->request->isPost()) {
            $this->throwReadOnly();
            $arrStatus = $this->statusAction();
            if ($arrStatus['result'] === 'running') {
                return ['result' => 'already_running', 'message' => 'Daemon is already running'];
            }

            $oBackend = new Backend();
            $oBackend->configdRun('devicemonitor start');
            sleep(1);

            $arrStatus = $this->statusAction();
            if ($arrStatus['result'] === 'running') {
                return ['result' => 'started', 'message' => 'Daemon started successfully'];
            } else {
                return ['result' => 'failed', 'message' => 'Failed to start daemon'];
            }
        }
        return ['result' => 'failed'];
    }

    /**
     * Stop daemona
     */
    public function stopAction()
    {
        if ($this->request->isPost()) {
            $this->throwReadOnly();
            $oBackend = new Backend();
            $oBackend->configdRun('devicemonitor stop');
            sleep(1);

            $arrStatus = $this->statusAction();
            if ($arrStatus['result'] === 'stopped') {
                return ['result' => 'stopped', 'message' => 'Daemon stopped successfully'];
            } else {
                return ['result' => 'failed', 'message' => 'Failed to stop daemon'];
            }
        }
        return ['result' => 'failed'];
    }

    /**
     * Restart daemona
     */
    public function restartAction()
    {
        if ($this->request->isPost()) {
            $this->throwReadOnly();
            $oBackend = new Backend();
            $oBackend->configdRun('devicemonitor restart');
            sleep(2);
            return $this->statusAction();
        }
        return ['result' => 'failed'];
    }
}
